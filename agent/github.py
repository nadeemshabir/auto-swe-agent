"""
agent/github.py
GitHub integration — the agent's connection to the outside world.

The ReAct loop (agent/loop.py) is the brain; this module is the hands that
reach into GitHub. It has two independent halves plus a little glue:

  1. REST client (`GitHubClient`) — fetch an issue, open / find a pull request,
     comment back on an issue. Pure standard library (urllib), so it adds no
     dependency. It is deliberately defensive about the things that actually
     break GitHub automations in production: rate limits (primary *and*
     secondary) and transient 5xx / network blips, both handled with bounded
     exponential backoff that honours `Retry-After` / `X-RateLimit-Reset`.
     The HTTP transport is injectable, so the whole client is testable offline.

  2. Git helpers — clone a repo, branch, commit the agent's edits, push. Thin,
     defensive wrappers over the `git` CLI. The auth token never appears in a
     URL, on a git command line or in the repo's stored config: git receives
     it through the subprocess environment (see `_auth_env`), and it is
     redacted from any surfaced error or log line. Git runs on the host in a
     workspace that untrusted code has touched, so every call is hardened
     (see `_GIT_HARDENING`, `_git_env` and `stage_all`): no hooks, no
     fsmonitor, no system or global config, none of the worker's secrets in
     its environment (clone, ls-remote and push get the GitHub header only),
     and no nested repository left for `git add` to step into. ls-remote and
     push do not run in the workspace at all, so its config cannot steer
     them (see `push`), and the commands that carry the header may use only
     the remote URL's own transport.

  glue: `parse_webhook_event` turns an `issues` webhook payload into an `Issue`,
  and `Issue.to_task()` turns an issue into the task string the loop consumes.
  `submit_changes()` ties git + REST together: commit -> push -> open/refresh PR.

Auth:  set GITHUB_TOKEN (a PAT or a GitHub App installation token).
       Optional GITHUB_API_URL for GitHub Enterprise (default api.github.com).

End-to-end shape (the orchestrator in workers/tasks.py will wire this up):

    issue   = client.get_issue("owner/repo", 42)
    ws      = clone(issue.repo, "/tmp/work", token=tok)
    base    = create_branch(ws, branch_for_issue(42))   # off the default branch
    ReActAgent(workspace=ws).run(issue.to_task())        # the brain edits files
    pr      = submit_changes(ws, repo=issue.repo, branch=branch_for_issue(42),
                             base=base, title=..., body=..., token=tok,
                             client=client)

Offline self-test:  python -m agent.github     (no token / no network needed)
"""

from __future__ import annotations

import base64
import contextlib
import functools
import json
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

# Load .env so GITHUB_TOKEN / GITHUB_API_URL are visible to os.getenv(),
# consistent with how agent/loop.py bootstraps configuration.
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:
    pass  # python-dotenv not installed; the user exports vars manually

try:
    from .envscrub import scrubbed_env
except ImportError:  # executed as a loose script rather than a package module
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from agent.envscrub import scrubbed_env

log = logging.getLogger("agent.github")

__all__ = [
    "GitHubError",
    "Issue",
    "PullRequest",
    "GitHubClient",
    "parse_webhook_event",
    "branch_for_issue",
    "clone",
    "create_branch",
    "configure_identity",
    "ignore_run_artifacts",
    "has_uncommitted_changes",
    "stage_all",
    "commit_all",
    "current_branch",
    "push",
    "submit_changes",
]

# ── configuration / constants ────────────────────────────────────────────────

DEFAULT_API_URL = "https://api.github.com"
GITHUB_API_VERSION = "2022-11-28"
USER_AGENT = "auto-swe-agent"

# A GitHub "owner/repo" slug. Owners and repo names allow alnum, '-', '_', '.'.
_REPO_SLUG = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?/"
                        r"[A-Za-z0-9_.-]+$")

# Statuses worth retrying. 403 is conditional (only when it is a rate limit),
# so it is handled separately rather than listed here.
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})

_GIT_TIMEOUT = 600          # seconds for any single git invocation
_HTTP_TIMEOUT = 30          # seconds per HTTP attempt
_MAX_RETRIES = 4            # extra attempts after the first (so 5 tries total)
_BACKOFF_BASE = 1.0         # seconds; delay ~= base * 2**attempt + jitter
_BACKOFF_CAP = 30.0         # never sleep longer than this between attempts


class GitHubError(Exception):
    """Any failure talking to GitHub — REST (network/HTTP) or git CLI.

    `status` is the HTTP status code when the failure came from a REST call
    (None for git/network errors), so callers can branch on e.g. 404 vs 422."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


# ═════════════════════════════════════════════════════════════════════════════
# Value objectsA Value Object is just a clean, typed container for data. Instead of passing messy dictionaries of raw API responses around our code, we convert them into strict objects (like Issue and PullRequest). This makes the code safer, prevents typos, and gives us auto-complete in our code editors
# ═════════════════════════════════════════════════════════════════════════════

@dataclass
class Issue:
    """A GitHub issue, normalized from either the REST API or a webhook payload.

    `repo` is the "owner/name" slug the issue lives in — webhooks carry it in a
    different place than the issue object itself, so we always thread it in."""
    repo: str
    number: int
    title: str
    body: str
    labels: list[str] = field(default_factory=list)
    author: str = ""
    html_url: str = ""

    @classmethod
    #The Conversion helper (from_api): This is a function that takes the messy API dictionary, cleans it up (e.g., stripping spaces), and extracts only the fields we care about.
    def from_api(cls, data: dict, repo: str) -> "Issue": 
        if not isinstance(data, dict):
            raise GitHubError("issue payload is not an object")
        labels = [
            (lbl.get("name", "") if isinstance(lbl, dict) else str(lbl))
            for lbl in (data.get("labels") or [])
        ]
        return cls(
            repo=repo,
            number=int(data.get("number", 0)),
            title=(data.get("title") or "").strip(),
            body=(data.get("body") or "").strip(),
            labels=[name for name in labels if name],
            author=((data.get("user") or {}).get("login") or ""),
            html_url=data.get("html_url") or "",
        )

    def to_task(self) -> str:
        """Render the issue as the task string fed to the ReAct loop.

        We give the model the title, body, and labels, plus an explicit
        reference so any PR/commit text it writes can cite the issue. We do NOT
        instruct it on *how* to fix — loop.py's system prompt owns the method."""
        lines = [
            f"Resolve GitHub issue #{self.number} in repository {self.repo}.",
            "",
            f"Title: {self.title or '(no title)'}",
        ]
        if self.labels:
            lines.append(f"Labels: {', '.join(self.labels)}")
        lines += ["", "Issue description:", self.body or "(no description provided)"]
        return "\n".join(lines)


@dataclass
class PullRequest:
    """A pull request the agent opened or found."""
    number: int
    html_url: str
    head: str          # the branch the changes live on
    base: str          # the branch the PR merges into
    created: bool      # True if we created it now, False if it already existed

    @classmethod
    def from_api(cls, data: dict, *, created: bool) -> "PullRequest":
        return cls(
            number=int(data.get("number", 0)),
            html_url=data.get("html_url") or "",
            head=((data.get("head") or {}).get("ref") or ""),
            base=((data.get("base") or {}).get("ref") or ""),
            created=created,
        )


# ═════════════════════════════════════════════════════════════════════════════
# HTTP transport (injectable so the client is testable offline)
# _RawResponse: Just a neat box to hold GitHub's reply, with the headers lowercased to make reading them easier later.
# _TransportError (Exception): Used strictly when the internet/system fails entirely (like if your cable is unplugged) before GitHub even gets the message.
# _urllib_transport: The actual engine room where Python physically reaches out and touches GitHub's servers over the internet.
# ═════════════════════════════════════════════════════════════════════════════

@dataclass
class _RawResponse:
    """A transport-level HTTP response. Header keys are lower-cased so callers
    never have to worry about case (HTTP header names are case-insensitive)."""
    status: int
    headers: dict[str, str]
    body: bytes


class _TransportError(Exception):
    """A connection-level failure (DNS, refused, reset, timeout) — distinct from
    an HTTP error status, which the transport returns as a normal _RawResponse."""


# A transport is: (method, url, headers, data_or_None, timeout) -> _RawResponse.
Transport = Callable[[str, str, dict, "bytes | None", float], _RawResponse]


def _urllib_transport(method: str, url: str, headers: dict,
                      data: bytes | None, timeout: float) -> _RawResponse:
    """Default transport over urllib. Returns a _RawResponse for *any* HTTP
    status (including 4xx/5xx) and raises _TransportError only for failures that
    never produced an HTTP response, so the retry logic can treat them apart."""
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return _RawResponse(
                resp.status,
                {k.lower(): v for k, v in resp.headers.items()},
                resp.read(),
            )
    except urllib.error.HTTPError as e:
        body = b""
        try:
            body = e.read()
        except Exception:  # pragma: no cover - body already consumed
            pass
        return _RawResponse(e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, body)
    except urllib.error.URLError as e:
        raise _TransportError(str(getattr(e, "reason", e)))
    except (TimeoutError, OSError) as e:  # pragma: no cover - socket-level
        raise _TransportError(str(e))


# ═════════════════════════════════════════════════════════════════════════════
# REST client
# ═════════════════════════════════════════════════════════════════════════════

class GitHubClient:
    """A small, robust GitHub REST client.

    Only the handful of endpoints the agent actually needs are exposed. Every
    call goes through `_request`, which owns auth headers, retries, rate-limit
    backoff, and error normalization. `transport`, `sleep`, and `now` are
    injectable purely so the whole thing can be exercised offline in _selftest.
    """

    def __init__(
        self,
        token: str | None = None,
        *,
        api_url: str | None = None,
        transport: Transport | None = None,
        max_retries: int = _MAX_RETRIES,
        timeout: float = _HTTP_TIMEOUT,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], float] = time.time,
    ):
        self.token = token or os.getenv("GITHUB_TOKEN") or ""
        self.api_url = (api_url or os.getenv("GITHUB_API_URL") or DEFAULT_API_URL).rstrip("/")
        self._transport = transport or _urllib_transport
        self.max_retries = max(0, int(max_retries))
        self.timeout = float(timeout)
        self._sleep = sleep
        self._now = now

    # ── public endpoints ─────────────────────────────────────────────────────

    def get_issue(self, repo: str, number: int) -> Issue:
        """Fetch a single issue. Raises GitHubError(status=404) if it is gone."""
        _validate_repo(repo)
        data = self._request("GET", f"/repos/{repo}/issues/{int(number)}")
        # The issues endpoint also returns PRs; a PR has a "pull_request" key.
        if isinstance(data, dict) and "pull_request" in data:
            raise GitHubError(f"{repo}#{number} is a pull request, not an issue")
        return Issue.from_api(data, repo)

    def get_default_branch(self, repo: str) -> str:
        """Return the repo's default branch (e.g. 'main')."""
        _validate_repo(repo)
        data = self._request("GET", f"/repos/{repo}")
        branch = (data or {}).get("default_branch")
        if not branch:
            raise GitHubError(f"could not determine default branch for {repo}")
        return branch

    def comment_on_issue(self, repo: str, number: int, body: str) -> str:
        """Post a comment on an issue (or PR). Returns the comment's html_url."""
        _validate_repo(repo)
        if not body or not body.strip():
            raise GitHubError("comment body is empty")
        data = self._request(
            "POST", f"/repos/{repo}/issues/{int(number)}/comments",
            body={"body": body},
        )
        return (data or {}).get("html_url", "")

    def find_pull_request(self, repo: str, head: str, base: str) -> PullRequest | None:
        """Return the open PR for `head` -> `base`, or None. `head` is a branch
        name; GitHub wants it namespaced as 'owner:branch' for cross-fork safety."""
        _validate_repo(repo)
        owner = repo.split("/", 1)[0]
        qualified = head if ":" in head else f"{owner}:{head}"
        data = self._request(
            "GET", f"/repos/{repo}/pulls",
            params={"head": qualified, "base": base, "state": "open"},
        )
        if isinstance(data, list) and data:
            return PullRequest.from_api(data[0], created=False)
        return None

    def create_pull_request(
        self, repo: str, *, head: str, base: str, title: str,
        body: str = "", draft: bool = False,
    ) -> PullRequest:
        """Open a PR. If one is already open for `head` -> `base` (GitHub
        answers 422), the existing PR is fetched and returned instead, with
        `created=False` and its title and body untouched — submit_changes()
        then rewrites them with update_pull_request()."""
        _validate_repo(repo)
        if not title or not title.strip():
            raise GitHubError("pull request title is empty")
        try:
            data = self._request(
                "POST", f"/repos/{repo}/pulls",
                body={"title": title, "head": head, "base": base,
                      "body": body, "draft": bool(draft)},
            )
            return PullRequest.from_api(data, created=True)
        except GitHubError as e:
            if e.status == 422:
                # 422 most commonly means "a pull request already exists" (an
                # earlier run on the same issue opened it) — adopt it rather
                # than fail the run.
                existing = self.find_pull_request(repo, head, base)
                if existing is not None:
                    log.info("PR for %s already exists: #%s", head, existing.number)
                    return existing
            raise

    def update_pull_request(
        self, repo: str, number: int, *, title: str, body: str,
    ) -> PullRequest:
        """Replace an existing PR's title and body. submit_changes() calls this
        when a re-run adopts the PR an earlier run opened, so the description
        matches the commit now on the branch rather than the earlier run's."""
        _validate_repo(repo)
        if not title or not title.strip():
            raise GitHubError("pull request title is empty")
        data = self._request(
            "PATCH", f"/repos/{repo}/pulls/{int(number)}",
            body={"title": title, "body": body},
        )
        return PullRequest.from_api(data, created=False)

    # ── request engine ───────────────────────────────────────────────────────

    def _url(self, path: str, params: dict | None = None) -> str:
        url = path if path.startswith("http") else f"{self.api_url}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        return url

    def _headers(self, has_body: bool) -> dict:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "User-Agent": USER_AGENT,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if has_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _request(self, method: str, path: str, *, body=None, params=None):
        """Perform one REST call with retries. Returns parsed JSON (dict/list),
        or {} for an empty 2xx body. Raises GitHubError on a non-retryable
        failure or once retries are exhausted."""
        url = self._url(path, params)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = self._headers(has_body=data is not None)

        last_desc = "unknown error"
        for attempt in range(self.max_retries + 1):
            try:
                resp = self._transport(method, url, headers, data, self.timeout)
            except _TransportError as e:
                last_desc = f"network error: {self._redact(str(e))}"
                if attempt < self.max_retries:
                    self._wait(self._backoff(attempt), attempt, last_desc)
                    continue
                raise GitHubError(f"{method} {self._safe_url(url)} failed: {last_desc}")

            if self._should_retry(resp) and attempt < self.max_retries:
                delay = self._retry_delay(resp, attempt)
                last_desc = f"HTTP {resp.status}"
                self._wait(delay, attempt, f"{last_desc} (will retry)")
                continue

            return self._parse(resp, method, url)

        # Defensive: the loop always returns or raises above.
        raise GitHubError(f"{method} {self._safe_url(url)} failed: {last_desc}")  # pragma: no cover

    def _should_retry(self, resp: _RawResponse) -> bool:
        if resp.status in _RETRYABLE_STATUS:
            return True
        # A 403 is retryable only when it is a rate limit (primary or secondary),
        # not when it is a genuine permission error.
        if resp.status == 403:
            return self._is_rate_limited(resp)
        return False

    @staticmethod
    def _is_rate_limited(resp: _RawResponse) -> bool:
        if resp.headers.get("retry-after"):
            return True                                  # secondary rate limit
        if resp.headers.get("x-ratelimit-remaining") == "0":
            return True                                  # primary rate limit
        return False

    def _retry_delay(self, resp: _RawResponse, attempt: int) -> float:
        # Honour an explicit Retry-After (seconds) when present.
        retry_after = resp.headers.get("retry-after")
        if retry_after and retry_after.isdigit():
            return min(float(retry_after), _BACKOFF_CAP)
        # Otherwise, if we are out of primary quota, wait until the reset epoch.
        if resp.headers.get("x-ratelimit-remaining") == "0":
            reset = resp.headers.get("x-ratelimit-reset")
            if reset and reset.isdigit():
                wait = float(reset) - self._now()
                return max(0.0, min(wait, _BACKOFF_CAP))
        return self._backoff(attempt)

    @staticmethod
    def _backoff(attempt: int) -> float:
        """Exponential backoff with full jitter, capped."""
        base = min(_BACKOFF_BASE * (2 ** attempt), _BACKOFF_CAP)
        return base + random.uniform(0.0, base * 0.25)

    def _wait(self, delay: float, attempt: int, why: str) -> None:
        log.warning("github: %s - retrying in %.1fs (attempt %d/%d)",
                    why, delay, attempt + 1, self.max_retries)
        if delay > 0:
            self._sleep(delay)

    def _parse(self, resp: _RawResponse, method: str, url: str):
        text = resp.body.decode("utf-8", "replace") if resp.body else ""
        if 200 <= resp.status < 300:
            if not text.strip():
                return {}
            try:
                return json.loads(text)
            except json.JSONDecodeError as e:
                raise GitHubError(f"malformed JSON from {self._safe_url(url)}: {e}")
        # Non-2xx: build the most helpful message GitHub gave us.
        message = ""
        try:
            payload = json.loads(text) if text.strip() else {}
            message = payload.get("message", "")
            errors = payload.get("errors")
            if errors:
                message += " — " + json.dumps(errors)
        except json.JSONDecodeError:
            message = text[:500]
        message = self._redact(message) or f"HTTP {resp.status}"
        raise GitHubError(
            f"{method} {self._safe_url(url)} -> {resp.status}: {message}",
            status=resp.status,
        )

    # ── secret hygiene ───────────────────────────────────────────────────────

    def _redact(self, text: str) -> str:
        if self.token and self.token in text:
            return text.replace(self.token, "***")
        return text

    def _safe_url(self, url: str) -> str:
        return self._redact(url)


# ═════════════════════════════════════════════════════════════════════════════
# Webhook parsing
# ═════════════════════════════════════════════════════════════════════════════

# Issue actions that should kick off an agent run. "opened" is the common case;
# "reopened"/"labeled" let a maintainer re-trigger. "edited" is intentionally
# excluded — body edits would re-run the agent on every typo fix.
_ACTIONABLE_ISSUE_ACTIONS = frozenset({"opened", "reopened", "labeled"})


def parse_webhook_event(
    payload: dict, *, event_type: str = "issues",
    actions: frozenset[str] = _ACTIONABLE_ISSUE_ACTIONS,
) -> Issue | None:
    """Turn an `issues` webhook payload into an Issue, or None if the event is
    not one we should act on (wrong event type, non-actionable action, a PR
    rather than an issue, or a bot author to avoid feedback loops).

    Returning None rather than raising is deliberate: a webhook receiver gets a
    firehose of events and should quietly ignore the irrelevant majority."""
    if not isinstance(payload, dict):
        return None
    if event_type != "issues":
        # Only issue events start a run today; PR/push events are out of scope.
        return None
    if payload.get("action") not in actions:
        return None

    issue = payload.get("issue")
    if not isinstance(issue, dict) or "pull_request" in issue:
        return None  # missing, or actually a pull request

    repo = ((payload.get("repository") or {}).get("full_name") or "").strip()
    if not repo or not _REPO_SLUG.match(repo):
        return None

    # Skip bot-authored issues so the agent never reacts to its own comments
    # or another automation, which is a classic infinite-loop trap.
    user = issue.get("user") or {}
    if user.get("type") == "Bot":
        return None

    return Issue.from_api(issue, repo)


# ═════════════════════════════════════════════════════════════════════════════
# Git helpers
# ═════════════════════════════════════════════════════════════════════════════

def branch_for_issue(number: int) -> str:
    """Deterministic branch name so re-running on the same issue replaces the
    contents of the same branch (and refreshes the same PR) instead of piling
    up new ones."""
    return f"agent/issue-{int(number)}"


def _remote_url(repo: str) -> str:
    """The repo's HTTPS git URL on github.com, or on the Enterprise host that
    GITHUB_API_URL names. It never carries credentials: clone, ls-remote and
    push get the token through their environment instead (see _auth_env)."""
    host = "github.com"
    api = os.getenv("GITHUB_API_URL", "")
    if api and "api.github.com" not in api:
        # Enterprise: api host is e.g. https://ghe.acme.com/api/v3
        host = urllib.parse.urlparse(api).netloc or host
    return f"https://{host}/{repo}.git"


def _basic_credential(token: str) -> str:
    """base64 of 'x-access-token:<token>': the HTTP Basic credential git sends
    for that user:password pair, and the form _auth_env hands to git."""
    return base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")


@functools.lru_cache(maxsize=1)
def _git_version() -> tuple[int, ...]:
    """(major, minor) of the git on PATH, or () when it cannot be determined
    (the git call that follows then reports the real problem)."""
    try:
        out = subprocess.run(["git", "--version"], capture_output=True, text=True,
                             errors="replace", timeout=30, env=_git_env()).stdout
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return ()
    m = re.search(r"(\d+)\.(\d+)", out or "")
    return (int(m.group(1)), int(m.group(2))) if m else ()


def _auth_env(url: str, token: str | None) -> dict[str, str] | None:
    """Environment for a git subprocess that authenticates to `url` with
    `token`, or None when there is no token (the call then gets the default
    _git_env(), with nothing added).

    It is built from _git_env(), so the only secret it adds is this header:
    GITHUB_TOKEN itself and the worker's other credentials are not in it. The
    token is never put in the URL: a URL with userinfo sits on the
    git command line, which any process in the container can read from
    /proc/<pid>/cmdline. Instead the child gets config entries through
    GIT_CONFIG_COUNT/GIT_CONFIG_KEY_n/GIT_CONFIG_VALUE_n (git 2.31+), appended
    to any the environment already sets:
      - http.<url>.extraHeader = "" first. git sends every extraHeader that
        matches the URL, and GIT_CONFIG_* in the environment may already hold
        one for the whole host, often an Authorization header (CI and
        private-dependency setups add one; system and global config are not
        read, see _GIT_ENV_HARDENING, and these commands do not run in the
        workspace, whose config its code can write, see push).
        GitHub answers 400 to a request with two Authorization headers. An
        empty value clears the headers collected so far, and at this
        exact-URL scope no inherited entry outranks it. Other extra headers
        set for the host are dropped too;
      - http.<url>.extraHeader = "Authorization: Basic <base64(x-access-token:
        <token>)>", the same credential the old URL userinfo produced, scoped
        to this repo's URL. Command-line-scope config is never written to
        .git/config;
      - credential.helper = "" (clears the helper list), so a rejected token
        fails instead of falling back to credentials a configured helper holds.
    GIT_ALLOW_PROTOCOL is set to the URL's own scheme: https for every URL
    _remote_url builds, file for a local path (as in the tests). It overrides
    any protocol.<name>.allow in config, and git applies it after any
    url.<base>.insteadOf or pushInsteadOf rewrite, so no config can move the
    command, header and all, to another transport: ssh with a configured
    core.sshCommand, a local repository whose hooks run, a remote helper.
    GIT_TERMINAL_PROMPT=0 makes git fail instead of prompting for a username
    when the token is rejected."""
    if not token:
        return None
    version = _git_version()
    if version and version < (2, 31):
        # An older git ignores GIT_CONFIG_COUNT and would quietly send no
        # credential at all; fail clearly, before any clone or push starts.
        raise GitHubError(
            f"git {'.'.join(map(str, version))} is too old: passing the GitHub "
            f"token through the environment needs git 2.31 or newer"
        )
    env = _git_env()
    existing = env.get("GIT_CONFIG_COUNT", "")
    n = int(existing) if existing.isdigit() else 0
    entries = [
        (f"http.{url}.extraHeader", ""),
        (f"http.{url}.extraHeader", f"Authorization: Basic {_basic_credential(token)}"),
        ("credential.helper", ""),
    ]
    for i, (key, value) in enumerate(entries, start=n):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    env["GIT_CONFIG_COUNT"] = str(n + len(entries))
    env["GIT_ALLOW_PROTOCOL"] = urllib.parse.urlsplit(url).scheme.lower() or "file"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _redact_token(text: str, token: str | None) -> str:
    if token:
        # The raw token, and the base64 Basic credential _auth_env builds from it.
        for secret in (token, _basic_credential(token)):
            text = text.replace(secret, "***")
    # Also catch the token even if only the userinfo form survived.
    return re.sub(r"x-access-token:[^@]+@", "x-access-token:***@", text)


# Host-side git must never execute code the repo (or the sandbox that ran the
# repo's tests) controls. A malicious workspace could carry .git/hooks/* or a
# core.fsmonitor command in .git/config; either would run ON THE HOST during a
# plain `git add/commit/push`. These -c overrides neutralize those vectors for
# every git invocation this module makes (the sandbox additionally masks .git
# from the container — see agent/sandbox.py — this is defense in depth).
# Command-line config outranks every config file and reaches the git children
# a command starts, except the far end of a local (file:// or path) remote,
# which git starts with only that repository's own config. It cannot unset a
# filter driver or diff.external that a repository's config defines: the
# protection there is that nothing untrusted can write that config. The
# Coder's tools refuse .git paths, the sandbox masks .git, and stage_all
# removes nested repositories, whose config a child git would read as its
# own. (With the sandbox off, the repo's tests run as the worker user and
# could write .git/config like any other file, which is why push() runs the
# commands that carry the GitHub credential outside the workspace.)
_GIT_HARDENING = [
    "-c", "core.hooksPath=/dev/null",     # never run repo-provided hooks
    "-c", "core.fsmonitor=",              # never run a repo-configured fsmonitor
    "-c", "protocol.ext.allow=never",     # no ext:: remote, which runs a command
    # The user-level attributes and ignore files, read from $XDG_CONFIG_HOME
    # or ~/.config/git even without a global config: code that once ran as
    # the worker user could plant a filter assignment or hide files there.
    "-c", "core.attributesFile=/dev/null",
    "-c", "core.excludesFile=/dev/null",
]

# No system or global git config either (GIT_CONFIG_GLOBAL needs git 2.32+):
# ~/.gitconfig is writable by the worker user, so a filter driver or include
# planted there by code that once ran on the host would run in every later
# `git add`. configure_identity() sets the committer per repository, which is
# all this module needs from config. And no replace refs (refs/replace): with
# the sandbox off, a test could add one that makes an object, such as the
# tree a staged change is compared with, read as another.
_GIT_ENV_HARDENING = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                      "GIT_NO_REPLACE_OBJECTS": "1"}


def _git_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """The environment for a host-side git process: `env`, by default the
    worker's environment with every secret removed (agent/envscrub.py; GIT_*
    variables are kept, as git's own settings, such as GIT_CONFIG_KEY_<n>,
    must survive), with system and global git config switched off. Git, and
    everything git starts (a remote helper, ssh, a filter), then carries none
    of the worker's credentials: an exec'd child is dumpable again, so
    same-user code could read them from /proc/<pid>/environ. The auth
    environment of clone, ls-remote and push (_auth_env) is built on this, and
    the only secret it adds is the GitHub header."""
    out = dict(env) if env is not None else scrubbed_env(keep_prefixes=("GIT_",))
    out.update(_GIT_ENV_HARDENING)
    return out


def _git(workspace: str | Path, *args: str, token: str | None = None,
         check: bool = True, timeout: int = _GIT_TIMEOUT,
         env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Run a git command inside `workspace`. On failure (when check=True) raises
    GitHubError with the token scrubbed from the whole message. Returns the
    completed process so callers can inspect returncode/stdout when
    check=False. The child gets _git_env(): no secrets, no system or global
    config. `env`, when given, replaces that scrubbed base (callers pass
    _auth_env(...) for commands that talk to GitHub); system and global
    config stay off either way.

    Output that is not valid UTF-8 never raises: a diff carries file content
    and git prints some file names byte for byte, so such bytes become
    U+FFFD (strict decoding raised UnicodeDecodeError here, and
    workers/tasks.py _capture_diff then gave the Reviewer no diff at all).
    Paths listed with -z, NUL-separated for a caller that hands them back to
    the filesystem (workers/tasks.py _restore_tree), are decoded as Python
    decodes file names (os.fsdecode, without newline translation), so each
    one still names the same file."""
    cmd = ["git", *_GIT_HARDENING, "-C", str(workspace), *args]
    paths = "-z" in args
    try:
        proc = subprocess.run(cmd, capture_output=True, text=not paths,
                              errors=None if paths else "replace",
                              timeout=timeout, env=_git_env(env))
    except FileNotFoundError:
        raise GitHubError("git is not installed or not on PATH")
    except subprocess.TimeoutExpired:
        # `from None`: the TimeoutExpired's own text repeats the full argv.
        raise GitHubError(_redact_token(
            f"git {args[0] if args else ''} timed out after {timeout}s", token)) from None
    if paths:
        proc.stdout = os.fsdecode(proc.stdout)
        proc.stderr = proc.stderr.decode("utf-8", "replace")
    if check and proc.returncode != 0:
        op = " ".join(str(a) for a in args[:2])
        raise _git_error(f"git {op}", proc, token)
    return proc


def _git_error(what: str, proc: subprocess.CompletedProcess,
               token: str | None) -> GitHubError:
    """GitHubError for a failed git command. The token is redacted from the
    whole message, since `what` can hold a URL as well as git's output."""
    detail = (proc.stderr or proc.stdout or "").strip()
    if token and "terminal prompts disabled" in detail:
        # The credential travels as a header (_auth_env), so git only asks for
        # a username after the server answered 401 to it.
        detail += "\n(GitHub likely rejected the token: check that it is valid and not expired)"
    return GitHubError(_redact_token(
        f"{what} failed (exit {proc.returncode}): {detail}", token))


def configure_identity(workspace: str | Path, *, name: str | None = None,
                       email: str | None = None) -> None:
    """Set the committer identity in the repository's own config, so commits
    succeed without any global git config — which host-side git never reads
    (see _GIT_ENV_HARDENING). Defaults are agent-specific."""
    name = name or os.getenv("GIT_AUTHOR_NAME", "auto-swe-agent")
    email = email or os.getenv("GIT_AUTHOR_EMAIL", "auto-swe-agent@users.noreply.github.com")
    _git(workspace, "config", "user.name", name)
    _git(workspace, "config", "user.email", email)


# What running a repository's code leaves in it: Python's bytecode and the
# caches of a test run. A fix never adds these, but `git add -A` stages every
# untracked file the repository's .gitignore does not cover. In a repository
# whose .gitignore does not list them, they reached the diff the Reviewer
# reads and the agent's commit, and a run that changed nothing opened a PR
# holding only bytecode.
RUN_ARTIFACT_PATTERNS = (
    "__pycache__/",
    "*.py[co]",
    ".pytest_cache/",
    ".hypothesis/",
    ".coverage",
    ".coverage.*",
)


def ignore_run_artifacts(workspace: str | Path) -> None:
    """Make git ignore RUN_ARTIFACT_PATTERNS in this repository by appending
    them to its .git/info/exclude. None of the repository's own files
    change, and the hardened _git still reads the file: it switches off only
    the user-level ignore file. Ignoring applies to untracked files only, so
    a file the repository already tracks is still staged when it changes.
    The sandbox masks .git, so code it runs cannot edit the list. clone()
    calls this, and so does the eval harness for its fixture workspaces."""
    rel = _git(workspace, "rev-parse", "--git-path", "info/exclude").stdout.strip()
    path = Path(workspace, rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write("\n# auto-swe-agent: files that running the code writes\n")
        f.write("".join(f"{p}\n" for p in RUN_ARTIFACT_PATTERNS))


def clone(repo: str, dest: str | Path, *, token: str | None = None,
          base: str | None = None, depth: int = 1) -> Path:
    """Clone `repo` into `dest` and return the path. The token (so private
    repos work) reaches git through its environment (see _auth_env), never the
    URL, so it is neither on the command line nor in `.git/config`: origin is
    the plain https URL, and git may use only that URL's transport. Sets a
    local committer identity and makes git ignore the files running the code
    writes (ignore_run_artifacts). `base` checks out a specific branch;
    `depth` shallow-clones (pass 0 for a full clone)."""
    _validate_repo(repo)
    token = token or os.getenv("GITHUB_TOKEN") or None
    dest = Path(dest)
    if dest.exists() and any(dest.iterdir()):
        raise GitHubError(f"clone destination is not empty: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)

    url = _remote_url(repo)
    env = _auth_env(url, token)
    args = ["clone"]
    if depth and depth > 0:
        args += ["--depth", str(depth)]
    if base:
        args += ["--branch", base]
    args += [url, str(dest)]
    # Run via a workspace-less git (no -C; the repo does not exist yet). Its
    # output is decoded as _git decodes it: bytes that are not UTF-8 (git
    # names the destination byte for byte) become U+FFFD instead of raising.
    try:
        proc = subprocess.run(["git", *_GIT_HARDENING, *args], capture_output=True,
                              text=True, errors="replace", timeout=_GIT_TIMEOUT,
                              env=_git_env(env))
    except FileNotFoundError:
        raise GitHubError("git is not installed or not on PATH")
    except subprocess.TimeoutExpired:
        raise GitHubError(f"git clone timed out after {_GIT_TIMEOUT}s") from None
    if proc.returncode != 0:
        raise _git_error("git clone", proc, token)

    configure_identity(dest)
    ignore_run_artifacts(dest)
    return dest


def current_branch(workspace: str | Path) -> str:
    """Return the current branch name, or 'HEAD' if detached. Uses
    `branch --show-current`, which (unlike `rev-parse HEAD`) also works on an
    unborn branch — a freshly `git init`'d repo with no commits yet."""
    proc = _git(workspace, "branch", "--show-current")
    return proc.stdout.strip() or "HEAD"


def create_branch(workspace: str | Path, branch: str, *,
                  base: str | None = None) -> str:
    """Create (or reset) `branch` and check it out. Returns the base branch the
    new branch was cut from — the caller passes this as the PR's base. If `base`
    is None, the currently checked-out branch is used as the base."""
    if not branch or not branch.strip():
        raise GitHubError("branch name is required")
    base = base or current_branch(workspace)
    # -B is idempotent: create the branch, or reset it to base if it exists.
    if base and base != branch:
        _git(workspace, "checkout", "-B", branch, base)
    else:
        _git(workspace, "checkout", "-B", branch)
    return base


def has_uncommitted_changes(workspace: str | Path) -> bool:
    """True if the working tree has staged or unstaged changes.

    Submodules are ignored: for a gitlink `git status` runs another status
    inside that nested repository, with its own config and filter drivers
    (see stage_all). The clone is never recursive, so any nested repository
    was planted by code that ran in the workspace."""
    proc = _git(workspace, "status", "--porcelain", "--ignore-submodules=all")
    return bool(proc.stdout.strip())


def _is_git_name(name: str) -> bool:
    """A path component git treats as its metadata. Compared in any letter
    case, as git itself refuses to track '.GIT' too (and a case-insensitive
    filesystem would find it as '.git')."""
    return name.lower() == ".git"


def stage_all(workspace: str | Path) -> list[str]:
    """Stage every change (`git add -A`) after removing every entry named .git
    below the workspace's top level. Returns the removed paths, relative to
    the workspace, in the order they were found; each removal is logged.

    A directory that holds a .git (a directory, a gitfile or a symlink) is a
    nested repository to git. Once one is recorded as a gitlink, `git add -A`
    in the top repository runs `git status` inside it, and that child git
    reads the nested repository's own config: a filter driver there runs on
    the host, as the worker. No -c override reaches that config, and code in
    the sandbox can build such a repository anywhere in /work but /work/.git.
    The clone is never recursive, so every nested .git was planted by code
    that ran in the workspace; git never tracks a .git component, so removing
    it loses no repository content. What `git add -A` then does with the
    directory depends on the index. Where it records a gitlink (a
    submodule's path), the gitlink stays as recorded and nothing inside the
    directory is staged: git never stages files under a gitlink, and with
    the nested .git gone it cannot read the submodule's HEAD, so it counts
    the gitlink as unchanged. Files code put there are in neither the diff
    nor the commit. Anywhere else the directory is now an ordinary one, and
    its files are staged like any others, so they are in the diff the
    Reviewer reads and in the commit alike (whether or not .gitmodules names
    the directory).

    The walk does not follow symlinks: a directory is removed with rmtree,
    and a file or symlink is unlinked. If a directory cannot be listed, or an
    entry cannot be removed, this raises GitHubError without staging, rather
    than let git find a nested repository the walk missed."""
    ws = Path(workspace)
    top = os.fspath(ws)
    removed: list[str] = []

    def unreadable(err: OSError) -> None:
        raise GitHubError(f"cannot check {err.filename or top} for nested git "
                          f"metadata ({err.strerror or err}); refusing to stage")

    for dirpath, dirnames, filenames in os.walk(top, onerror=unreadable):
        if dirpath != top:
            for name in [n for n in (*dirnames, *filenames) if _is_git_name(n)]:
                path = Path(dirpath, name)
                try:
                    if path.is_symlink() or not path.is_dir():
                        path.unlink()
                    else:
                        shutil.rmtree(path)
                except OSError as e:
                    raise GitHubError(f"could not remove nested git metadata "
                                      f"{path}: {e}; refusing to stage") from e
                rel = path.relative_to(ws).as_posix()
                log.warning("removed %s before staging: a nested git repository "
                            "(planted by code that ran in the workspace; the "
                            "clone is not recursive)", rel)
                removed.append(rel)
        # Never descend into git metadata: the workspace's own .git at the top
        # level, and whatever was just removed below it.
        dirnames[:] = [d for d in dirnames if not _is_git_name(d)]
    _git(ws, "add", "-A")
    return removed


def commit_all(workspace: str | Path, message: str) -> bool:
    """Stage every change (stage_all) and commit. Returns True if a commit was
    made, False if there was nothing to commit (so the caller can skip opening
    an empty PR)."""
    if not message or not message.strip():
        raise GitHubError("commit message is required")
    stage_all(workspace)
    # `diff --cached --quiet` exits 0 when the index is empty -> nothing staged.
    staged = _git(workspace, "diff", "--cached", "--quiet", check=False)
    if staged.returncode == 0:
        return False
    # --no-verify is belt-and-braces on top of _GIT_HARDENING's hooksPath
    # override: agent commits must never trigger repo-controlled hook code.
    _git(workspace, "commit", "--no-verify", "-m", message)
    return True


def push(workspace: str | Path, branch: str, *, repo: str,
         token: str | None = None, force: bool = True) -> None:
    """Push `branch` to the repo's https URL. The token reaches git through
    its environment (see _auth_env), so it is never on the command line and
    never stored.

    With force (the default) the push replaces whatever the remote branch
    holds: a re-run on the same issue branches from the base again, so its
    commit does not descend from the earlier run's. The lease is explicit:
    `git ls-remote` reads the branch's current sha, and the push carries
    --force-with-lease=refs/heads/<branch>:<that sha>, or an empty sha
    ("must not exist yet") when there is no such branch. A bare
    --force-with-lease cannot work here: it compares against a
    remote-tracking ref, which a push to a URL from a fresh single-branch
    clone never has, so git rejected every re-run as "stale info". If the
    branch moves, or is created, between the lookup and the push, the push is
    rejected instead of clobbering those commits. Commits already on the
    branch at lookup time, including any a person pushed there, are replaced;
    the replaced sha is logged.

    Neither ls-remote nor the push runs in the workspace. Code that ran there
    can write its .git/config (with the sandbox off, the repo's tests run as
    the worker user), and the config of the repository a command runs in
    applies to it: a rewrite of the URL to an ssh command or to a local
    repository with hooks, or proxy and TLS settings for the host, would
    hand that code the credential. Both run in a fresh bare repository that
    holds only the branch (_push_repository), with git told which repository
    it is (GIT_DIR) rather than left to search for one."""
    _validate_repo(repo)
    token = token or os.getenv("GITHUB_TOKEN") or None
    url = _remote_url(repo)
    auth = _auth_env(url, token)
    ref = f"refs/heads/{branch}"
    with _push_repository(workspace, ref, token=token) as git_dir:
        env = auth if auth is not None else _git_env()
        env["GIT_DIR"] = str(git_dir)
        args = ["push"]
        if force:
            listing = _git(git_dir, "ls-remote", url, ref, token=token, env=env).stdout
            # ls-remote matches patterns against ref-name tails; keep the exact ref.
            current = next((line.split("\t")[0] for line in listing.splitlines()
                            if line.split("\t")[1:] == [ref]), "")
            if current:
                log.info("%s exists on the remote at %s; replacing it", ref, current)
            args.append(f"--force-with-lease={ref}:{current}")
        args += [url, f"{ref}:{ref}"]
        _git(git_dir, *args, token=token, env=env)


@contextlib.contextmanager
def _push_repository(workspace: str | Path, ref: str, *, token: str | None = None):
    """A fresh bare repository holding `ref`, copied from `workspace`, for
    push() to run its credential-bearing commands in. Yields its path and
    removes it on exit, whether or not the push worked.

    It is made in a new private directory (tempfile.mkdtemp, mode 0700; that
    keeps out other users, not the worker's own) with an empty template, so
    it has no hooks or other files beyond what git needs, and its config is
    git's defaults. The branch is copied by a plain fetch, which may use only
    the file transport and carries no credential. That alone would not be
    enough: code running during the copy could write this repository's
    config, which the credential-bearing commands then read. What keeps
    repository code out of the copy is that only upload-pack reads the
    workspace, and git restricts that side of a fetch so that it can serve
    an untrusted repository: it runs no hooks, ignores
    uploadpack.packObjectsHook in repository config and, since git's May
    2024 security releases (2.39.4 and 2.45.1 among them), does not lazily
    fetch missing objects (a lazy fetch would run `git fetch` with the
    workspace's config). A shallow workspace, as clone() makes, stays
    shallow: --update-shallow takes its boundary along.
    """
    try:
        tmp = tempfile.mkdtemp(prefix="agent-push-")
    except OSError as e:
        raise GitHubError(f"could not create a repository for the push: {e}") from e
    try:
        git_dir = Path(tmp, "repo.git")
        env = _git_env()
        env["GIT_DIR"] = str(git_dir)
        _git(tmp, "init", "--quiet", "--bare", "--template=", token=token, env=env)
        env["GIT_ALLOW_PROTOCOL"] = "file"
        try:
            _git(git_dir, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules",
                 "--no-auto-gc", "--update-shallow", os.path.abspath(workspace),
                 f"+{ref}:{ref}", token=token, env=env)
        except GitHubError as e:
            raise GitHubError(f"could not copy {ref} from the workspace to push it: {e}") from e
        yield git_dir
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ═════════════════════════════════════════════════════════════════════════════
# High-level orchestration
# ═════════════════════════════════════════════════════════════════════════════

def submit_changes(
    workspace: str | Path, *, repo: str, branch: str, base: str,
    title: str, body: str = "", token: str | None = None,
    client: GitHubClient | None = None, draft: bool = False,
) -> PullRequest | None:
    """Commit the agent's edits, push the branch, and open (or refresh) a PR.

    Returns the PullRequest, or None if the working tree had no changes to
    commit (nothing to propose). Wraps the three steps so the orchestrator in
    workers/tasks.py has a single call for "turn edits into a PR". On a re-run
    for the same issue the push replaces the branch's contents (see push());
    if the earlier run's PR is still open it is adopted (`created=False`) and
    its title and body are rewritten to describe this run's commit."""
    token = token or os.getenv("GITHUB_TOKEN") or None
    if not commit_all(workspace, f"{title}\n\n{body}".strip()):
        log.info("no changes to commit for %s; skipping PR", branch)
        return None
    push(workspace, branch, repo=repo, token=token)
    client = client or GitHubClient(token=token)
    pr = client.create_pull_request(
        repo, head=branch, base=base, title=title, body=body, draft=draft,
    )
    if not pr.created:
        # The branch now holds this run's commit; without this the PR would
        # keep describing (fix, verification, test evidence) the earlier one.
        client.update_pull_request(repo, pr.number, title=title, body=body)
    return pr


# ── validation helper ─────────────────────────────────────────────────────────

def _validate_repo(repo: str) -> None:
    if not repo or not _REPO_SLUG.match(repo):
        raise GitHubError(f"invalid repository slug {repo!r}; expected 'owner/name'")


# ═════════════════════════════════════════════════════════════════════════════
# Offline self-test  (no token, no network — exercises the robustness paths)
# ═════════════════════════════════════════════════════════════════════════════

def _selftest() -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    failures: list[str] = []

    def check(name: str, cond: bool, extra: str = "") -> None:
        status = "ok  " if cond else "FAIL"
        print(f"  [{status}] {name}" + (f" — {extra}" if extra and not cond else ""))
        if not cond:
            failures.append(name)

    print("repo-slug validation")
    for good in ("owner/repo", "a-b.c/d_e.f"):
        try:
            _validate_repo(good); check(f"accepts {good!r}", True)
        except GitHubError:
            check(f"accepts {good!r}", False)
    for bad in ("", "noslash", "a/b/c", "/x", "x/"):
        try:
            _validate_repo(bad); check(f"rejects {bad!r}", False)
        except GitHubError:
            check(f"rejects {bad!r}", True)

    print("webhook parsing")
    payload = {
        "action": "opened",
        "repository": {"full_name": "octo/widget"},
        "issue": {
            "number": 7, "title": "Crash on empty input",
            "body": "Steps to reproduce...", "html_url": "https://github.com/octo/widget/issues/7",
            "user": {"login": "alice", "type": "User"},
            "labels": [{"name": "bug"}, {"name": "p1"}],
        },
    }
    issue = parse_webhook_event(payload)
    check("parses opened issue", issue is not None and issue.number == 7)
    check("captures repo", issue is not None and issue.repo == "octo/widget")
    check("captures labels", issue is not None and issue.labels == ["bug", "p1"])
    check("to_task mentions title", issue is not None and "Crash on empty input" in issue.to_task())
    check("ignores non-actionable action",
          parse_webhook_event({**payload, "action": "edited"}) is None)
    check("ignores PRs",
          parse_webhook_event({**payload, "issue": {**payload["issue"], "pull_request": {}}}) is None)
    check("ignores bot authors",
          parse_webhook_event({**payload, "issue": {**payload["issue"], "user": {"type": "Bot"}}}) is None)
    check("branch_for_issue is deterministic", branch_for_issue(7) == "agent/issue-7")

    print("REST client — retry + redaction (fake transport, no network)")
    SECRET = "ghp_SECRETTOKEN12345"
    calls = {"n": 0}

    def fake_transport(method, url, headers, data, timeout):
        calls["n"] += 1
        # First call: simulate a primary rate-limit 403, then succeed.
        if calls["n"] == 1:
            return _RawResponse(403, {"x-ratelimit-remaining": "0",
                                      "x-ratelimit-reset": "5"}, b'{"message":"rate limited"}')
        if method == "GET" and url.endswith("/issues/7"):
            body = json.dumps({"number": 7, "title": "T", "body": "B",
                               "user": {"login": "alice"}, "labels": []}).encode()
            return _RawResponse(200, {}, body)
        if method == "POST" and url.endswith("/pulls"):
            assert SECRET not in url
            body = json.dumps({"number": 42, "html_url": "https://github.com/octo/widget/pull/42",
                               "head": {"ref": "agent/issue-7"}, "base": {"ref": "main"}}).encode()
            return _RawResponse(201, {}, body)
        return _RawResponse(404, {}, b'{"message":"not found"}')

    slept: list[float] = []
    client = GitHubClient(token=SECRET, transport=fake_transport,
                          sleep=lambda s: slept.append(s), now=lambda: 0.0)
    got = client.get_issue("octo/widget", 7)
    check("retried past rate limit", calls["n"] == 2)
    check("backed off once", len(slept) == 1)
    check("returned issue after retry", got.number == 7)
    pr = client.create_pull_request("octo/widget", head="agent/issue-7", base="main", title="Fix")
    check("opened PR", pr.number == 42 and pr.created)

    # 422 -> adopt existing PR
    calls["n"] = 99

    def conflict_transport(method, url, headers, data, timeout):
        if method == "POST":
            return _RawResponse(422, {}, b'{"message":"A pull request already exists"}')
        return _RawResponse(200, {}, json.dumps([
            {"number": 5, "html_url": "u", "head": {"ref": "agent/issue-7"}, "base": {"ref": "main"}}
        ]).encode())

    c2 = GitHubClient(token=SECRET, transport=conflict_transport, sleep=lambda s: None)
    pr2 = c2.create_pull_request("octo/widget", head="agent/issue-7", base="main", title="Fix")
    check("adopts existing PR on 422", pr2.number == 5 and not pr2.created)

    # A re-run rewrites the adopted PR's title and body (PATCH).
    patched: list = []

    def patch_transport(method, url, headers, data, timeout):
        patched.append((method, url.rsplit("/repos/", 1)[-1], json.loads(data or b"null")))
        return _RawResponse(200, {}, json.dumps(
            {"number": 5, "html_url": "u", "head": {"ref": "agent/issue-7"}, "base": {"ref": "main"}}
        ).encode())

    c4 = GitHubClient(token=SECRET, transport=patch_transport, sleep=lambda s: None)
    c4.update_pull_request("octo/widget", 5, title="Fix v2", body="run 2")
    check("update_pull_request PATCHes title + body",
          patched == [("PATCH", "octo/widget/pulls/5", {"title": "Fix v2", "body": "run 2"})],
          str(patched))

    # Error message must never leak the token.
    def forbidden_transport(method, url, headers, data, timeout):
        return _RawResponse(401, {}, f'{{"message":"bad creds {SECRET}"}}'.encode())

    c3 = GitHubClient(token=SECRET, transport=forbidden_transport, sleep=lambda s: None)
    try:
        c3.get_issue("octo/widget", 7)
        check("raises on 401", False)
    except GitHubError as e:
        check("raises on 401", e.status == 401)
        check("redacts token in error", SECRET not in str(e), str(e))

    print("git helpers (real git, temp repo, no remote)")
    if _git_available():
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d) / "repo"
            ws.mkdir()
            _git(ws, "init", "-q")
            configure_identity(ws)
            # Make an initial commit so HEAD exists (mirrors a real clone).
            (ws / "README.md").write_text("hello\n", encoding="utf-8")
            check("initial commit_all commits", commit_all(ws, "init") is True)
            base = create_branch(ws, branch_for_issue(7))
            check("created branch", current_branch(ws) == "agent/issue-7")
            check("branch cut from base", base in ("master", "main"))
            check("clean tree after branch", not has_uncommitted_changes(ws))
            (ws / "fix.py").write_text("x = 1\n", encoding="utf-8")
            check("dirty tree detected", has_uncommitted_changes(ws))
            check("commit_all commits change", commit_all(ws, "fix") is True)
            check("commit_all no-ops when clean", commit_all(ws, "again") is False)
            (ws / "sub" / ".git").mkdir(parents=True)          # a planted nested repo
            (ws / "sub" / "x.py").write_text("y = 1\n", encoding="utf-8")
            check("stage_all removes nested git metadata",
                  stage_all(ws) == ["sub/.git"] and not (ws / "sub" / ".git").exists())
            check("token redaction helper", "***" in _redact_token(
                "https://x-access-token:ghp_x@github.com/o/r.git", "ghp_x"))
            check("redacts the base64 credential too", _basic_credential(SECRET) not in
                  _redact_token(f"Authorization: Basic {_basic_credential(SECRET)}", SECRET))
    else:
        print("  [skip] git not on PATH")

    print("git auth — token in the child's environment, never on its command line")
    if _git_available():
        url = "https://github.com/octo/widget.git"
        try:
            env = _auth_env(url, SECRET) or {}

            def header_for(target: str) -> str:
                return subprocess.run(
                    ["git", "config", "--get-urlmatch", "http.extraheader", target],
                    capture_output=True, text=True, env=env, timeout=30).stdout.strip()

            check("git reads the credential header for the repo URL",
                  header_for(url) == f"Authorization: Basic {_basic_credential(SECRET)}")
            check("header is scoped to that repo", header_for("https://github.com/octo/other.git") == "")
            check("never prompts for a username", env.get("GIT_TERMINAL_PROMPT") == "0")
        except GitHubError as e:   # git older than 2.31
            check("git reads the credential header for the repo URL", False, str(e))
        check("no token, no auth environment", _auth_env(url, None) is None)
    else:
        print("  [skip] git not on PATH")

    print("re-run push (real git, local bare repo standing in for GitHub)")
    if _git_available():
        with tempfile.TemporaryDirectory() as d:
            remote, seed = Path(d) / "remote.git", Path(d) / "seed"
            seed.mkdir()
            _git(d, "init", "-q", "--bare", str(remote))
            _git(seed, "init", "-q")
            configure_identity(seed)
            (seed / "app.py").write_text("x = 0\n", encoding="utf-8")
            commit_all(seed, "base")
            # Same default branch name as the bare repo's HEAD, so clones check it out.
            _git(seed, "push", "-q", str(remote), f"HEAD:refs/heads/{current_branch(seed)}")
            real_remote_url = globals()["_remote_url"]
            globals()["_remote_url"] = lambda repo: remote.as_uri()  # file:// keeps --depth
            try:
                for n in (1, 2):
                    # Each run clones afresh and branches from the base again, as
                    # workers/tasks.py does, so run 2 does not descend from run 1.
                    ws = clone("octo/widget", Path(d) / f"run{n}")
                    create_branch(ws, branch_for_issue(7))
                    (ws / "app.py").write_text(f"x = {n}\n", encoding="utf-8")
                    commit_all(ws, f"fix, run {n}")
                    # Code that ran in the workspace can write its config; the
                    # push must not follow a rewrite planted there.
                    planted = (Path(d) / "planted.git").as_uri()
                    _git(ws, "config", f"url.{planted}.pushInsteadOf", remote.as_uri())
                    push(ws, branch_for_issue(7), repo="octo/widget")
                    on_remote = _git(d, "--git-dir", str(remote), "rev-parse",
                                     f"refs/heads/{branch_for_issue(7)}").stdout.strip()
                    local = _git(ws, "rev-parse", "HEAD").stdout.strip()
                    check(f"run {n} push puts its commit on the branch, "
                          f"ignoring the workspace's config", on_remote == local)
            except GitHubError as e:
                check("re-run push replaces the branch", False, str(e))
            finally:
                globals()["_remote_url"] = real_remote_url
    else:
        print("  [skip] git not on PATH")

    print()
    if failures:
        print(f"SELF-TEST FAILED: {len(failures)} check(s) failed -> {failures}")
        return 1
    print("self-test OK — github client, webhook parsing, and git helpers all work.")
    print("Set GITHUB_TOKEN and pass --issue owner/repo#N to fetch a real issue.")
    return 0


def _git_available() -> bool:
    try:
        subprocess.run(["git", "--version"], capture_output=True, timeout=10,
                       env=_git_env())
        return True
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return False


# ═════════════════════════════════════════════════════════════════════════════
# CLI
# ═════════════════════════════════════════════════════════════════════════════

def _main(argv: list[str]) -> int:
    import argparse

    p = argparse.ArgumentParser(description="GitHub integration for the autonomous SWE agent.")
    p.add_argument("--issue", metavar="OWNER/REPO#N",
                   help="Fetch and print an issue as a task. Omit for the offline self-test.")
    args = p.parse_args(argv)

    if not args.issue:
        return _selftest()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    m = re.match(r"^(.+?)#(\d+)$", args.issue.strip())
    if not m:
        print("error: --issue must look like owner/repo#123", file=sys.stderr)
        return 2
    repo, number = m.group(1), int(m.group(2))
    try:
        issue = GitHubClient().get_issue(repo, number)
    except GitHubError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print("=" * 70)
    print(issue.to_task())
    print("=" * 70)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
