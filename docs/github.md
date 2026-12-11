# GitHub Integration (`agent/github.py`) — Deep Dive

This is the full reference for `agent/github.py`. It is written so that if you read it top to bottom you understand **where this piece fits in the project**, **what it does and why**, **how every part of the code works**, and **what to build next**. It is longer than a typical README on purpose — it doubles as the design notes and the onboarding doc for this module.

---

## 0. Where this fits — the project so far

The autonomous SWE agent is a pipeline. An issue comes in on one end, a pull request comes out the other, with no human in the loop:

```
  GitHub issue
       │
       ▼
 ┌───────────────┐   ┌──────────────────┐   ┌───────────────┐   ┌──────────────┐
 │  github.py    │──▶│  retrieval.py    │──▶│   loop.py     │──▶│  github.py   │
 │  read issue   │   │  understand repo │   │  ReAct: plan, │   │  branch,     │
 │  → task text  │   │  (RAG over AST)  │   │  edit, test   │   │  commit, PR  │
 └───────────────┘   └──────────────────┘   └───────────────┘   └──────────────┘
       (in)               (context)              (brain)              (out)
```

What already existed before this module:

| Component | File | Role | Status |
|---|---|---|---|
| Codebase understanding | `agent/retrieval.py` | Parses the repo's ASTs (tree-sitter), embeds chunks (sentence-transformers), stores them in ChromaDB, and assembles token-budgeted context for a query. | Done |
| ReAct loop ("the brain") | `agent/loop.py` | Drives an LLM through Reason → Act → Observe, with a `Budget` controller and workspace-confined tools (`read_file`, `edit_file`, `run_tests`, …). | Done |
| Provider abstraction | `agent/providers/` | Lets the loop run on Anthropic **or** Gemini via `LLM_PROVIDER` (with a matching `LLM_MODEL`), behind an `LLMProvider` interface. | Done |

**This module — `agent/github.py` — is the two ends of the pipeline:** the *input* (turn a GitHub issue into the task string the loop consumes) and the *output* (turn the loop's file edits into a branch, a commit, a push, and a pull request). It is what makes the agent's work reach the outside world. Before it, the loop could fix code in a local folder; after it, the agent can be handed a real issue number and answer with a real PR.

The deliberate non-goal: this module does **not** decide *how* to fix anything (that's the loop) and does **not** run untrusted code in isolation (that's `agent/sandbox.py`). It only handles the GitHub I/O, and hardens the git it runs in a workspace that untrusted code has touched (§5).

In the running system the orchestrator (`run_issue` in `workers/tasks.py`) puts more around the loop: a baseline test run and a Planner before it, an independent test run and a Reviewer after it. Code context starts from exact locations in the issue (`agent/localize.py`) and a structural repo map (`agent/repomap.py`), with `retrieval.py`'s semantic search as a helper. This module is still both ends of that pipeline. [workflow_webhook_to_pr.md](workflow_webhook_to_pr.md) walks through every stage.

---

## 1. The mental model: REST client + git helpers + glue

`github.py` has **two independent halves and a thin layer of glue**. Keeping them independent matters: the REST half can be tested with zero git, the git half can be tested with zero network, and either could be replaced without touching the other.

1. **REST client (`GitHubClient`)** — talks to GitHub's HTTP API to read issues, open, find and update PRs, and comment. Pure standard library.
2. **Git helpers** — shell out to the `git` CLI to clone, branch, commit, and push the actual code. Git runs on the host in a workspace where the repository's own code has run, so every call is hardened (§5).
3. **Glue** — `parse_webhook_event` (a webhook payload → an `Issue`), `Issue.to_task()` (an issue → the loop's task string), and `submit_changes()` (commit → push → open or refresh the PR in one call).

### Two design rules that shaped everything

- **Add no dependency.** The project already installs heavy ML/LLM packages. The GitHub layer adds *nothing* — the REST client is built on `urllib` (stdlib), and git operations call the `git` binary you already have. The only runtime requirements are `git` on `PATH` (2.31 or newer when a token is used, §5) and `GITHUB_TOKEN` in the environment.
- **Make it testable offline.** Network code that can only be tested against the live API is, in practice, never tested. So the HTTP transport, the sleep function, and the clock are all *injected* into `GitHubClient`. In tests we pass fakes; in production it uses the real ones. The entire retry/backoff/redaction machinery runs in `_selftest` with no network and no mocking library (more in §7).

---

## 2. The value objects

These are the plain data shapes that flow through the module. Both are `@dataclass`es with `from_api` constructors, so the messy provider JSON is normalized in exactly one place.

### `Issue`

```python
@dataclass
class Issue:
    repo: str                 # "owner/name" — threaded in separately (see below)
    number: int
    title: str
    body: str
    labels: list[str] = field(default_factory=list)
    author: str = ""
    html_url: str = ""
```

Why `repo` is a separate field and not read from the issue JSON: the REST issue object and the webhook payload put the repository slug in *different* places (the webhook has it under `repository.full_name`, the issue object doesn't carry it at all in a convenient form). Rather than dig for it differently in each path, we always pass it in explicitly. `from_api(data, repo)` does the normalization — note it defends against labels being either `{"name": ...}` objects (REST) or bare strings, and strips empties.

The important method is **`to_task()`** — this is the seam between this module and the loop:

```python
def to_task(self) -> str:
    lines = [
        f"Resolve GitHub issue #{self.number} in repository {self.repo}.",
        "",
        f"Title: {self.title or '(no title)'}",
    ]
    if self.labels:
        lines.append(f"Labels: {', '.join(self.labels)}")
    lines += ["", "Issue description:", self.body or "(no description provided)"]
    return "\n".join(lines)
```

It gives the model the title, labels, body, and an explicit `#N in owner/repo` reference (so any commit/PR text the model writes can cite the issue) — but it says **nothing about how to fix the bug**. That instruction lives in `loop.py`'s `DEFAULT_SYSTEM` prompt. Keeping the "what" (this issue) separate from the "how" (the loop's method) means we can change the agent's working style without touching GitHub parsing, and vice versa.

### `PullRequest`

```python
@dataclass
class PullRequest:
    number: int
    html_url: str
    head: str        # branch the changes live on
    base: str        # branch the PR merges into
    created: bool    # True if we opened it now, False if it already existed
```

The `created` flag is what makes re-runs honest: the caller can tell whether it opened a fresh PR or adopted an existing one. `submit_changes` rewrites an adopted PR's title and body, and the orchestrator's comment on the issue says "opened" or "updated" accordingly (§4, §6).

---

## 3. The transport abstraction (why the client is testable at all)

Before the client itself, understand the layer beneath it. A *transport* is just a function with this shape:

```python
# (method, url, headers, data_or_None, timeout) -> _RawResponse
Transport = Callable[[str, str, dict, "bytes | None", float], _RawResponse]
```

and a `_RawResponse` is a tiny struct:

```python
@dataclass
class _RawResponse:
    status: int
    headers: dict[str, str]   # keys lower-cased — HTTP header names are case-insensitive
    body: bytes
```

The default transport, `_urllib_transport`, wraps `urllib`. The subtle and important part is its **error contract**:

- An HTTP *status* — including `403`, `404`, `500` — is **returned** as a normal `_RawResponse`. `urllib` raises `HTTPError` for non-2xx, so we catch it and convert it back into a response object. This is what lets the retry logic *inspect* a `403`'s headers to decide whether it's a rate limit.
- A *connection-level* failure — DNS failure, connection refused, reset, timeout — never produced an HTTP response, so it is **raised** as `_TransportError`. The retry logic treats this category separately (it can always be retried; there are no headers to consult).

```python
def _urllib_transport(method, url, headers, data, timeout) -> _RawResponse:
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return _RawResponse(resp.status,
                                {k.lower(): v for k, v in resp.headers.items()},
                                resp.read())
    except urllib.error.HTTPError as e:           # 4xx/5xx → still a response
        body = e.read() if ... else b""
        return _RawResponse(e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, body)
    except urllib.error.URLError as e:            # never connected → raise
        raise _TransportError(str(getattr(e, "reason", e)))
```

Because `GitHubClient` accepts *any* callable with this signature, the test suite passes a **fake transport** that returns canned `_RawResponse`s — simulating a rate-limited `403` followed by a `200`, a `422` conflict, a `401`, etc. — and the entire client behaves exactly as it would against real GitHub, with no socket ever opened. That is the single most important design choice in the file.

---

## 4. The REST client (`GitHubClient`) in detail

### Construction

```python
def __init__(self, token=None, *, api_url=None, transport=None,
             max_retries=_MAX_RETRIES, timeout=_HTTP_TIMEOUT,
             sleep=time.sleep, now=time.time):
    self.token   = token or os.getenv("GITHUB_TOKEN") or ""
    self.api_url = (api_url or os.getenv("GITHUB_API_URL") or DEFAULT_API_URL).rstrip("/")
    self._transport = transport or _urllib_transport
    ...
    self._sleep = sleep      # injected → tests pass a no-op / recorder
    self._now   = now        # injected → tests pass a fixed clock
```

`token`, `api_url`, `transport`, `sleep`, and `now` all have production defaults but can be overridden. The three injected behaviours (`transport`, `sleep`, `now`) exist purely so the retry/backoff logic is deterministic and instant under test.

### The request engine: `_request`

Every public method funnels through `_request`, which is the heart of the client. The loop is short, so here it is in full with annotations:

```python
def _request(self, method, path, *, body=None, params=None):
    url = self._url(path, params)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = self._headers(has_body=data is not None)

    last_desc = "unknown error"
    for attempt in range(self.max_retries + 1):          # 1 try + N retries
        try:
            resp = self._transport(method, url, headers, data, self.timeout)
        except _TransportError as e:                     # never connected
            last_desc = f"network error: {self._redact(str(e))}"
            if attempt < self.max_retries:
                self._wait(self._backoff(attempt), attempt, last_desc)
                continue                                 # retry
            raise GitHubError(f"{method} {self._safe_url(url)} failed: {last_desc}")

        if self._should_retry(resp) and attempt < self.max_retries:
            delay = self._retry_delay(resp, attempt)     # how long to wait
            self._wait(delay, attempt, f"HTTP {resp.status} (will retry)")
            continue                                     # retry

        return self._parse(resp, method, url)            # success or hard fail
```

Read it as three outcomes per attempt:

1. **Couldn't connect** → retry with plain backoff, or give up after the budget.
2. **Connected, but the status says "try again"** → retry after a smartly-chosen delay.
3. **Connected with a final answer** (2xx, or a 4xx we shouldn't retry) → hand off to `_parse`, which either returns JSON or raises.

The headers (`_headers`) always include `Accept: application/vnd.github+json`, the pinned `X-GitHub-Api-Version`, and a `User-Agent` (GitHub rejects requests without one). `Authorization: Bearer <token>` is added only when a token is present, and `Content-Type: application/json` only when there's a body.

### Deciding *whether* to retry: `_should_retry` + `_is_rate_limited`

```python
def _should_retry(self, resp):
    if resp.status in _RETRYABLE_STATUS:      # {429, 500, 502, 503, 504}
        return True
    if resp.status == 403:                    # 403 is the tricky one
        return self._is_rate_limited(resp)
    return False
```

`429` and the `5xx` family are always transient — retry. The interesting case is **`403`**: GitHub returns `403` for *both* "you don't have permission" (never retry — it'll fail forever) *and* "you hit a rate limit" (definitely retry — it'll succeed later). We disambiguate by the headers:

```python
@staticmethod
def _is_rate_limited(resp):
    if resp.headers.get("retry-after"):                 # secondary rate limit
        return True
    if resp.headers.get("x-ratelimit-remaining") == "0":# primary rate limit
        return True
    return False
```

A genuine permission `403` has neither header, so it correctly falls through to "don't retry" and surfaces immediately as an error.

### Deciding *how long* to wait: `_retry_delay` + `_backoff`

```python
def _retry_delay(self, resp, attempt):
    retry_after = resp.headers.get("retry-after")       # 1. explicit instruction
    if retry_after and retry_after.isdigit():
        return min(float(retry_after), _BACKOFF_CAP)
    if resp.headers.get("x-ratelimit-remaining") == "0":# 2. wait for quota reset
        reset = resp.headers.get("x-ratelimit-reset")
        if reset and reset.isdigit():
            wait = float(reset) - self._now()           # reset is an epoch second
            return max(0.0, min(wait, _BACKOFF_CAP))
    return self._backoff(attempt)                       # 3. fall back to backoff
```

The priority order matters:

1. If GitHub sent a **`Retry-After`** (it does for *secondary* rate limits — the abuse/concurrency limiter), obey it exactly.
2. Otherwise, if we're out of **primary** quota, `X-RateLimit-Reset` is the Unix timestamp when the quota refills — wait precisely until then (this is why `now` is injectable: the test pins it so the math is deterministic).
3. Otherwise (a plain `5xx`/`429` with no timing hint), fall back to exponential backoff with jitter:

```python
@staticmethod
def _backoff(attempt):                       # attempt = 0, 1, 2, ...
    base = min(_BACKOFF_BASE * (2 ** attempt), _BACKOFF_CAP)   # 1s, 2s, 4s, 8s … cap 30s
    return base + random.uniform(0.0, base * 0.25)             # + jitter
```

Every delay is capped at `_BACKOFF_CAP` (30s) so a misbehaving server can never make the agent hang for minutes. The jitter avoids a thundering herd if many runs back off in lockstep. `_wait` logs the reason and only actually sleeps when `delay > 0` (a subtlety the self-test caught — see §7).

### Turning a response into a result: `_parse`

```python
def _parse(self, resp, method, url):
    text = resp.body.decode("utf-8", "replace") if resp.body else ""
    if 200 <= resp.status < 300:
        return json.loads(text) if text.strip() else {}   # empty body → {}
    # non-2xx: surface GitHub's own "message" (+ "errors"), token-scrubbed
    ...
    raise GitHubError(f"{method} {url} -> {resp.status}: {message}", status=resp.status)
```

Two things worth noting: a successful-but-empty body (e.g. a `204`) returns `{}` rather than crashing on `json.loads("")`; and the raised `GitHubError` carries the HTTP **`status`** as an attribute, which is what makes `create_pull_request` able to specifically catch `422`.

### Secret hygiene

The REST client sends the token only in the `Authorization` header, never in a URL. `_redact(text)` replaces it with `***` wherever it appears, and every error message and URL is run through it before being surfaced (`_safe_url`), so a `GitHubError` from this client never carries the token, even when GitHub echoes it back. The git helpers have their own, wider redaction (§5).

### The public endpoints (built on top of all that)

- **`get_issue(repo, number)`** → `Issue`. Validates the slug, GETs `/repos/{repo}/issues/{n}`. The issues endpoint *also* returns PRs (a PR is an issue with a `pull_request` key), so it guards against that and raises a clear error rather than handing a PR to the loop as if it were an issue.
- **`get_default_branch(repo)`** → `str`. GETs `/repos/{repo}` and reads `default_branch` (so we cut feature branches off `main`/`master`/whatever the repo actually uses, instead of assuming).
- **`comment_on_issue(repo, number, body)`** → the comment's `html_url`. For posting status back ("I'm on it" / "opened #42").
- **`find_pull_request(repo, head, base)`** → `PullRequest | None`. Lists open PRs for a branch. GitHub wants the head qualified as `owner:branch`, so it adds the owner prefix if missing.
- **`create_pull_request(repo, head=, base=, title=, body=, draft=)`** → `PullRequest`. The **idempotency** centrepiece:

```python
try:
    data = self._request("POST", f"/repos/{repo}/pulls", body={...})
    return PullRequest.from_api(data, created=True)
except GitHubError as e:
    if e.status == 422:                      # "a pull request already exists"
        existing = self.find_pull_request(repo, head, base)
        if existing is not None:
            return existing                  # adopt it, created=False
    raise
```

If the branch already has an open PR, GitHub answers `422`. Instead of crashing, the client finds and returns the existing PR (`created=False`), with its title and body untouched.

- **`update_pull_request(repo, number, *, title, body)`** → `PullRequest`. `PATCH /repos/{repo}/pulls/{number}` with a new title and body. `submit_changes` calls it on an adopted PR, so the description matches the commit now on the branch instead of the earlier run's (§6). It needs the same pull-request write permission as opening a PR; a failure raises `GitHubError`.

---

## 5. The git helpers in detail

These are module-level functions (not methods) that wrap the `git` CLI. Git runs **on the host**, in a workspace where the repository's own tests have already run (in the sandbox, or in the worker with the sandbox off), so every command is hardened against what that code could have planted, and the token reaches only the three commands that talk to GitHub, through their environment.

### How every git command is hardened

Every helper goes through `_git` (`clone`, which has no repository yet, builds the same command itself):

```python
def _git(workspace, *args, token=None, check=True, timeout=_GIT_TIMEOUT, env=None):
    cmd = ["git", *_GIT_HARDENING, "-C", str(workspace), *args]   # -C runs git *in* the repo
    paths = "-z" in args                                           # NUL-separated path lists
    proc = subprocess.run(cmd, capture_output=True, text=not paths,
                          errors=None if paths else "replace",
                          timeout=timeout, env=_git_env(env))
    ...                                                            # -z output: os.fsdecode
    if check and proc.returncode != 0:
        raise _git_error(f"git {op}", proc, token)                 # redacted, see below
    return proc
```

| Layer | Setting | What it stops |
|---|---|---|
| `_GIT_HARDENING`, on the command line | `-c core.hooksPath=/dev/null` | hooks planted in `.git/hooks/` |
| | `-c core.fsmonitor=` | an fsmonitor command in `.git/config` |
| | `-c protocol.ext.allow=never` | `ext::` remotes, which run a command |
| | `-c core.attributesFile=/dev/null`, `-c core.excludesFile=/dev/null` | the user-level attributes and ignore files (in `$XDG_CONFIG_HOME/git` or `~/.config/git`, read even without a global config), where code that once ran as the worker's user could plant a filter assignment or hide files |
| `_GIT_ENV_HARDENING`, in the environment | `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null` | system and global config: `~/.gitconfig` is writable by the worker's user, so a filter driver or include planted there would run in every later `git add`. `GIT_CONFIG_GLOBAL` needs git 2.32 or newer; an older git silently reads `~/.gitconfig` |
| | `GIT_NO_REPLACE_OBJECTS=1` | replace refs (`refs/replace`), which a test could add to make one object, such as the tree a change is compared with, read as another |
| `_git_env()` | the worker's environment with its secrets removed (`agent/envscrub.py`), `GIT_*` variables kept | the worker's credentials in git's environment and in everything git starts (a remote helper, ssh, a filter): an exec'd child is dumpable, so same-user code could read them from `/proc/<pid>/environ` |
| `commit_all` | `git commit --no-verify` | hooks, a second time |
| `stage_all` | nested `.git` entries removed before `git add -A` | a planted repository's own config (below) |

Command-line config outranks every config file and reaches the git processes a command starts, with one exception: the far end of a local (`file://` or plain path) remote, which git starts with only that repository's own config. And `-c` cannot unset a filter driver or `diff.external` that the repository's own config defines. The protection there is that nothing untrusted writes that config: the Coder's tools refuse `.git` paths, the sandbox masks `.git`, `stage_all` removes nested repositories, and the orchestrator's diff for the Reviewer passes `--no-ext-diff --no-textconv`. With the sandbox off, the repository's tests run as the worker's user and can write `.git/config` like any other file; that is why `push` runs the commands that carry the token outside the workspace (below), and why the sandbox-off mode is for repositories you trust ([sandbox.md](sandbox.md#security-model)).

Because system and global config are not read, a git setting the deployment needs (a proxy, a CA bundle, a URL rewrite) has to reach the agent's git through the environment: the `https_proxy` family, `GIT_SSL_CAINFO`, or `GIT_CONFIG_COUNT` / `GIT_CONFIG_KEY_<n>` / `GIT_CONFIG_VALUE_<n>`. `_git_env` keeps every `GIT_*` variable for that reason (`GIT_CONFIG_KEY_<n>` contains "KEY", which the scrub would otherwise drop), so a `GIT_*` variable set on the worker applies to all of its git commands.

**Output decoding.** Output that is not valid UTF-8 never raises: a diff carries file content, and git prints some file names byte for byte, so invalid bytes become U+FFFD (with strict decoding, one such byte would cost the Reviewer its whole diff). Path lists from commands run with `-z` are decoded with `os.fsdecode` instead, so each name still names the same file on disk. `clone` decodes the same way.

**Errors.** A missing git binary, a timeout and a non-zero exit all raise `GitHubError`, and the whole message is redacted (`_redact_token`): the raw token, the base64 credential built from it, and any `x-access-token:…@` userinfo, in git's output and in the command part alike. A timeout is raised `from None`, because `TimeoutExpired`'s own text repeats the command line. `check=False` lets a caller inspect the return code instead of raising (used by `commit_all`).

### `clone` — and how the token stays off disk

```python
def clone(repo, dest, *, token=None, base=None, depth=1) -> Path:
    url = _remote_url(repo)                 # https://github.com/owner/repo.git, no credentials
    env = _auth_env(url, token)             # the token as a header; None without a token
    args = ["clone"] + (["--depth", str(depth)] if depth > 0 else []) \
                     + (["--branch", base] if base else []) + [url, str(dest)]
    proc = subprocess.run(["git", *_GIT_HARDENING, *args], capture_output=True,
                          text=True, errors="replace", env=_git_env(env), ...)
    ...
    configure_identity(dest)
    ignore_run_artifacts(dest)
    return dest
```

To clone a **private** repo git must authenticate, and the obvious way, `https://x-access-token:TOKEN@github.com/...`, leaves the token where others can read it: in `.git/config` as `remote.origin.url`, and, while git runs, on its command line, which any process in the container can read from `/proc/<pid>/cmdline`. So the URL never carries credentials, and the token reaches git only through the child's environment. `_auth_env(url, token)` builds that environment from `_git_env()`, so the only secret in it is this one, and appends three config entries through `GIT_CONFIG_COUNT` / `GIT_CONFIG_KEY_<n>` / `GIT_CONFIG_VALUE_<n>`, after any entries the environment already sets:

1. `http.<url>.extraHeader = ""`. git sends every `extraHeader` that matches the URL, and GitHub answers `400` to a request with two `Authorization` headers. An empty value clears the headers collected so far, so a host-wide header (CI and private-dependency setups often add one) cannot ride along. Such a header can reach these commands only through `GIT_CONFIG_*` in the worker's environment: system and global config are not read, `clone` has no repository config yet, and `ls-remote` and `push` run in a fresh repository of their own (below). Other extra headers set for the host are dropped too.
2. `http.<url>.extraHeader = "Authorization: Basic <base64(x-access-token:TOKEN)>"`: the same credential the URL userinfo would produce, scoped to this repository's URL and sent on every request.
3. `credential.helper = ""`, which clears the helper list: a rejected token fails instead of falling back to credentials a configured helper holds, and no helper is handed the token.

It also sets `GIT_ALLOW_PROTOCOL` to the URL's own scheme (https for every URL `_remote_url` builds; file for a local path, as in the tests). That overrides any `protocol.<name>.allow` in config and applies after `url.<base>.insteadOf` and `pushInsteadOf` rewrites, so no config can move a command, header and all, to another transport (ssh with a configured `core.sshCommand`, a local repository whose hooks run, a remote helper); git fails with "transport '<name>' not allowed". A `GIT_ALLOW_PROTOCOL` in the worker's environment is overridden for these commands. And `GIT_TERMINAL_PROMPT=0` makes git fail instead of prompting for a username when the token is rejected.

Command-scope config is never written to disk, so `origin` is the plain HTTPS URL and nothing in `.git/config` holds the token. While `clone`, `ls-remote` and `push` run, the header is in their environment, where code running as the worker's user can read it from `/proc/<pid>/environ`; that is one of the reasons the sandbox-off mode is for repositories you trust.

What follows from this:

- **git 2.31 or newer** is needed when a token is used, for `GIT_CONFIG_COUNT`. An older git would quietly send no credential, so `_auth_env` checks the version first and raises `GitHubError` ("git X.Y is too old: passing the GitHub token through the environment needs git 2.31 or newer") before anything starts. The worker image, on Debian bookworm, has 2.39.
- **An invalid or expired token fails at the clone** when `clone` is called with it, public repositories included, because the header goes on every request, with "(GitHub likely rejected the token: check that it is valid and not expired)" added to git's "terminal prompts disabled" error. In `run_issue` the REST issue fetch comes first and already fails with `401` ("Bad credentials"), so such a run ends as `github_error` before the clone; there the clone's hint shows only when git rejects a token the REST API accepted.
- **A clone timeout** (600 s) or a missing git binary raises `GitHubError`, so the run ends as `github_error`.

`_remote_url(repo)` returns `https://github.com/<repo>.git`, or the host that `GITHUB_API_URL` names for GitHub Enterprise. `depth=1` shallow-clones by default for speed; pass `0` for full history. `configure_identity` is called so commits work without any global identity, and `ignore_run_artifacts` so the files running the code writes stay out of the PR (below).

### `current_branch` — the unborn-branch gotcha

```python
def current_branch(workspace) -> str:
    proc = _git(workspace, "branch", "--show-current")
    return proc.stdout.strip() or "HEAD"
```

The obvious implementation, `git rev-parse --abbrev-ref HEAD`, **fails on a brand-new repo with no commits yet** ("ambiguous argument 'HEAD'"). `git branch --show-current` returns the branch name even on such an *unborn* branch, and an empty string when detached (we map that to `"HEAD"`). The self-test caught this exact failure (§7).

### `create_branch` — deterministic, idempotent

```python
def create_branch(workspace, branch, *, base=None) -> str:
    base = base or current_branch(workspace)
    if base and base != branch:
        _git(workspace, "checkout", "-B", branch, base)   # create/reset from base
    else:
        _git(workspace, "checkout", "-B", branch)
    return base                                            # caller uses this as the PR base
```

`-B` (capital) creates the branch or *resets* it if it already exists — so re-running is safe. It returns the base branch it cut from, which the caller threads into the PR as the merge target. Branch names come from:

```python
def branch_for_issue(number) -> str:
    return f"agent/issue-{number}"          # e.g. "agent/issue-42"
```

Deterministic on purpose: issue #42 always maps to `agent/issue-42`, so a re-run targets the same branch and therefore the same PR, instead of littering the repo with `agent-fix-1`, `agent-fix-2`, … ([Re-running an issue](#re-running-an-issue), §6).

### `stage_all` — no nested repository for `git add` to step into

```python
def stage_all(workspace) -> list[str]:
    for dirpath, dirnames, filenames in os.walk(workspace):    # does not follow symlinks
        if dirpath != workspace:
            for name in [n for n in (*dirnames, *filenames) if n.lower() == ".git"]:
                ...   # rmtree a directory, unlink a gitfile or a symlink, log a WARNING
        dirnames[:] = [d for d in dirnames if d.lower() != ".git"]
    _git(workspace, "add", "-A")
```

A directory that holds a `.git` (a directory, a gitfile or a symlink) is a nested repository to git. Once one is recorded as a gitlink, `git add -A` in the top repository runs `git status` inside it, and that child git reads the nested repository's own config, which no `-c` override reaches: a filter driver there would run on the host, as the worker. Code in the sandbox can build such a repository anywhere in `/work` except the masked `/work/.git`. So before every host-side staging (`commit_all`, and the orchestrator's diff for the Reviewer, its undo of an unfinished re-run and its last check before the commit), `stage_all` removes every entry named `.git`, in any letter case, below the workspace's top level, logs each removal, and only then runs `git add -A`. The clone is never recursive, so every nested `.git` was planted by code that ran in the workspace, and git never tracks a `.git` path component, so removing one loses no repository content. If a directory cannot be listed, or an entry cannot be removed, it raises `GitHubError` without staging rather than let git find a repository the walk missed.

What `git add -A` then does with the directory depends on the index:

- **Where the index records a gitlink** (a submodule's path), the gitlink stays as recorded and nothing inside the directory is staged: git never stages files under a gitlink, and with the nested `.git` gone it cannot read the submodule's HEAD, so it counts the gitlink as unchanged. Files code put there are in neither the Reviewer's diff nor the commit.
- **Anywhere else** the directory is an ordinary one again, and its files are staged like any others, so they appear in the diff the Reviewer reads and in the commit alike, whether or not `.gitmodules` names the directory.

`has_uncommitted_changes` ignores submodules (`--ignore-submodules=all`) for the same reason.

### `commit_all` — returns a boolean so we never open an empty PR

```python
def commit_all(workspace, message) -> bool:
    stage_all(workspace)
    staged = _git(workspace, "diff", "--cached", "--quiet", check=False)
    if staged.returncode == 0:               # exit 0 = nothing staged
        return False
    _git(workspace, "commit", "--no-verify", "-m", message)
    return True
```

`git diff --cached --quiet` exits `0` when the index is empty and `1` when there's something staged — so it's a clean "is there anything to commit?" probe. Returning `False` lets the orchestrator skip the push-and-PR entirely when the agent made no changes (a failed run shouldn't produce an empty PR). `--no-verify` is belt-and-braces on top of the `core.hooksPath` override: an agent commit never runs repo-controlled hook code.

### `push` — a private repository and an explicit lease

```python
def push(workspace, branch, *, repo, token=None, force=True):
    url, ref = _remote_url(repo), f"refs/heads/{branch}"
    auth = _auth_env(url, token)
    with _push_repository(workspace, ref, token=token) as git_dir:   # a fresh bare copy of the branch
        env = auth if auth is not None else _git_env()
        env["GIT_DIR"] = str(git_dir)
        args = ["push"]
        if force:
            current = ...   # the ref's sha from `git ls-remote <url> <ref>`, or ""
            args.append(f"--force-with-lease={ref}:{current}")
        _git(git_dir, *args, url, f"{ref}:{ref}", token=token, env=env)
```

**Why not push from the workspace.** The config of the repository a git command runs in applies to it, and with the sandbox off the repository's tests run as the worker's user and can write the workspace's `.git/config`. A `url.<base>.insteadOf` or `pushInsteadOf` rewrite of the GitHub URL to an ssh command or to a local repository whose hooks run, `core.sshCommand`, proxy and TLS settings for the host, a `credential.helper`, `remote.<url>.*`: any of them would hand the credential-bearing command, header and all, to that code. So neither `ls-remote` nor the push runs in the workspace. `_push_repository` creates a new private directory under `$TMPDIR` (`tempfile.mkdtemp`, mode 0700, prefix `agent-push-`), initialises a bare repository there with an empty template (no hook files, git's default config), and copies the branch into it with a plain local fetch that carries no credential and may use only the file transport. Both credential-bearing commands then run there, with `GIT_DIR` naming that repository, and the directory is deleted afterwards, whether or not the push worked. A branch missing from the workspace fails at the copy ("could not copy refs/heads/<branch> from the workspace to push it"), before any command that carries the token runs.

**Why a fetch into the copy.** A credential-free copy is not enough by itself: what keeps repository code out of it is that only `upload-pack`, the far end of that fetch, reads the workspace, and git restricts that side so that it can serve an untrusted repository. It runs no hooks, ignores `uploadpack.packObjectsHook` from repository config, and, since git's May 2024 security releases (2.39.4 and 2.45.1 among them), does not lazily fetch missing objects, which would run `git fetch` with the workspace's config. The worker image installs Debian bookworm's git 2.39 and so relies on Debian's security updates for that last part: rebuild the image to pick them up. Do not set `GIT_NO_LAZY_FETCH=0` on the worker; `GIT_*` variables reach the agent's git, and that one turns the lazy fetch back on. The same reasoning limits the credential-bearing commands to their URL's own transport (`GIT_ALLOW_PROTOCOL`, above): a redirect to a local repository would start its far end with that repository's config and hooks, and with the header in its environment.

**What the private directory does not stop.** Mode 0700 keeps out other users, not the worker's own. With the sandbox off, any process of the worker's user running at that moment, such as one the tests left running outside their process group (a `setsid` or double-fork daemon, which the test run's process-group kill misses) or the tests of another run going on at the same time (the compose worker runs two at a time), can still write the push repository's config, for example an `http.proxy` or `http.sslVerify=false` for the GitHub URL, which `ls-remote` and the push then read while they carry the header; `GIT_ALLOW_PROTOCOL` stops only a switch to another transport. Such a process can also read the header from `/proc/<pid>/environ` of those commands while they run. With the sandbox on, the container is paused while host-side git runs. The full trusted-mode picture is in [sandbox.md](sandbox.md#security-model).

**The lease.** With `force` (the default) the push replaces whatever the remote branch holds: a re-run branches from the base again, so its commit does not descend from the earlier run's. `git ls-remote <url> refs/heads/<branch>` reads the branch's current sha, and the push carries `--force-with-lease=refs/heads/<branch>:<sha>`, or an empty sha ("must not exist yet") when there is no such branch, with the refspec `refs/heads/<branch>:refs/heads/<branch>`. A bare `--force-with-lease` cannot work here: it compares against a remote-tracking ref, which a push to a URL from a fresh single-branch clone never has, so git rejected every re-run as `stale info`. If the branch moves, or is created, between the lookup and the push, the push is rejected instead of clobbering those commits. Commits already on the branch at lookup time, including any a person pushed there, are replaced, and the replaced sha is logged (`refs/heads/agent/issue-N exists on the remote at <sha>; replacing it`).

**Disk.** During a push, `$TMPDIR` (default `/tmp`) needs room for a copy of the branch's objects, about the size of the workspace's `.git/objects` for a depth-1 clone. If the worker is killed mid-push, an `agent-push-*` directory can remain until the container is recreated; it holds no credential.

### `configure_identity`

Sets `user.name` / `user.email` in the clone's own `.git/config` (from `GIT_AUTHOR_NAME` / `GIT_AUTHOR_EMAIL`, defaulting to `auto-swe-agent` / `auto-swe-agent@users.noreply.github.com`). Host-side git reads no global or system config, so without it `git commit` would fail; the agent's commits use this identity, unless `GIT_AUTHOR_*` or `GIT_COMMITTER_*` variables in the worker's environment override it, as git lets them. The worker image's system-wide identity (`/etc/gitconfig`) serves only other git processes in the container: repository tests that commit when they run in the worker, and operator shells.

### `ignore_run_artifacts` — what running the code writes stays out of the PR

Running a repository's code leaves files behind: Python's bytecode (`__pycache__/`, `*.pyc`) and the caches of a test run (`.pytest_cache/`, `.hypothesis/`, `.coverage`). A fix never adds them, but `git add -A` stages every untracked file the repository's `.gitignore` does not cover, and host-side git reads no user-level ignore file (`core.excludesFile=/dev/null`). In a repository whose `.gitignore` did not list them, they were in the Reviewer's diff and in the agent's commit. A run whose Coder changed nothing still found the tree dirty, and opened a PR that held only bytecode instead of ending as `no_changes`.

`clone` therefore appends `RUN_ARTIFACT_PATTERNS` to the clone's own `.git/info/exclude`. That changes none of the repository's files, and host-side git still reads it. It applies to untracked files only, so a file the repository already tracks is staged as usual when it changes. For bytecode that a repository tracks, every test run, on the host and in the sandbox, has `PYTHONDONTWRITEBYTECODE=1`, so Python and pytest write no `.pyc` and a tracked one stays as it was. The sandbox masks `.git`, so code it runs cannot edit the list. The eval harness applies the same list to its fixture workspaces before the baseline commit.

---

## 6. The glue

### `parse_webhook_event` — and the infinite-loop guards

The webhook receiver, `webhook_github` in `app/main.py`, hands raw payloads to this function. It returns an `Issue` to act on, or `None` to ignore:

```python
def parse_webhook_event(payload, *, event_type="issues", actions=_ACTIONABLE_ISSUE_ACTIONS):
    if not isinstance(payload, dict): return None
    if event_type != "issues": return None
    if payload.get("action") not in actions: return None     # only opened/reopened/labeled
    issue = payload.get("issue")
    if not isinstance(issue, dict) or "pull_request" in issue: return None   # it's a PR, not an issue
    repo = (payload.get("repository") or {}).get("full_name", "").strip()
    if not repo or not _REPO_SLUG.match(repo): return None
    if (issue.get("user") or {}).get("type") == "Bot": return None           # don't react to bots
    return Issue.from_api(issue, repo)
```

It returns `None` rather than raising because a webhook endpoint receives a *firehose* of events and should quietly ignore the irrelevant majority — raising would turn every "comment created" event into an error. The guards encode hard-won automation lessons:

- **Only `opened` / `reopened` / `labeled`** trigger a run. `edited` is deliberately excluded — otherwise fixing a typo in the issue body would re-run the whole agent.
- **`"pull_request" in issue`** detects that the payload is actually a PR (GitHub's issue events include PRs) and skips it. *(Note: this checks key **presence**, not truthiness — an earlier truthiness check was a bug, because the field can be an empty-ish object. See §7.)*
- **Bot authors are skipped.** This is the classic infinite-loop trap: if the agent (or any bot) opens an issue or comments, and that fires a webhook that starts another run, you get runaway automation. Filtering `user.type == "Bot"` cuts the loop.

### How `app/main.py` calls it

`webhook_github` runs its security checks first and only then asks `parse_webhook_event` whether the event matters:

1. A body over `MAX_WEBHOOK_BODY_BYTES` (default 1 MB) gets `413`.
2. The `X-Hub-Signature-256` HMAC is checked against `GITHUB_WEBHOOK_SECRET` in constant time; a bad signature gets `403`, and with no secret configured every webhook is rejected.
3. Malformed JSON or a missing `X-GitHub-Event` header gets `400`.
4. The `X-GitHub-Delivery` ID is claimed by inserting a `webhook_events` row. A delivery whose earlier claim was already resolved (`enqueued` or `skipped`) gets `202` ("duplicate webhook ignored") and is not enqueued again; one whose claim is still `received` is processed again, even if that earlier attempt is still in flight ([persistence.md §4](persistence.md#4-idempotency--webhook-deduplication)).
5. `parse_webhook_event(payload, event_type=...)` returning `None` gets `204`, and so does a repository outside `AGENT_REPO_ALLOWLIST` when one is set. Since a non-actionable event is not an error, GitHub has nothing to retry. The worker checks the allowlist again before it touches the repository, for tasks that reach the queue without the API.
6. Otherwise `run_issue` is enqueued under a freshly minted `run_id`, and the response is `202` with that id.

### `submit_changes` — the output pipeline in one call

```python
def submit_changes(workspace, *, repo, branch, base, title, body="",
                   token=None, client=None, draft=False) -> PullRequest | None:
    if not commit_all(workspace, f"{title}\n\n{body}".strip()):
        return None                                          # nothing changed → no PR
    push(workspace, branch, repo=repo, token=token)
    client = client or GitHubClient(token=token)
    pr = client.create_pull_request(repo, head=branch, base=base,
                                    title=title, body=body, draft=draft)
    if not pr.created:                                       # adopted an earlier run's PR
        client.update_pull_request(repo, pr.number, title=title, body=body)
    return pr
```

This is the single "turn the agent's edits into a PR" call the orchestrator uses (step 10 of `run_issue` in `workers/tasks.py`): commit → push → open the PR, or adopt and refresh the one already open, returning `None` when there was nothing to propose.

### Re-running an issue

A `reopened` or `labeled` event, or a manual `POST /runs`, starts a fresh run for an issue the agent has worked on before. (One that arrives while a run for the issue is still active stands down as `skipped_duplicate`.) The new run clones afresh, so its branch starts again from the default branch, and:

1. `branch_for_issue` gives it the same branch name, `agent/issue-N`.
2. `push` replaces the branch on GitHub under the explicit lease, and logs the commit it replaced. Commits on the branch, including any a person added, are dropped from it; a push that lands between the lookup and the agent's push makes the push fail instead, and the run ends as `github_error`.
3. `create_pull_request` gets `422` while the earlier PR is open, adopts it (`created=False`), and `submit_changes` rewrites its title and body with this run's description. If that `PATCH` fails, the run ends as `github_error`, although the branch was already updated.
4. The orchestrator's comment on the issue then reads "🤖 Pull request updated: <url>" rather than "opened".

### What the orchestrator puts in the PR body

`submit_changes` takes the title and body as arguments; `run_issue` builds them deterministically from the run's outputs, with no extra model call. The title is `Fix #<n>: <issue title>`. The body contains, in order:

- `Closes #<n>`, then **Issue** and **Root cause** from the Planner and **Fix**, the final summary of the last Coder run that completed (first 1,500 characters).
- Up to three warnings, when they apply. **This PR also holds edits nobody reviewed or verified**: a review-round re-run stopped part-way and its edits could not be undone, so the sections below all predate them. **This PR holds changes nobody reviewed**: files that changed in the workspace after the last diff for review was taken (skipped when the first warning is shown). **This PR holds commits nobody reviewed**: the agent's branch no longer points at the commit it was created at, and the files those commits changed. The last two each name at most ten files, then how many more. With the sandbox on, the paused container and the masked `.git` leave nothing that could cause the last two ([workflow_webhook_to_pr.md](workflow_webhook_to_pr.md), Stage 8).
- **Independent verification**, when `VERIFY_TESTS` is on (the default) and the Coder completed. It gives the verdict of the orchestrator's own test run compared with the baseline taken before any edit (`passed`, `failed_regression`, `failed_preexisting`, `failed`, `no_tests` or `error`; a regression is flagged "Do not merge without investigation"), followed by the last 2,500 characters of output in a collapsed block.
- **Test Evidence**: the Coder's own 🔴 Red / 🟢 Green excerpts when its summary contains them. Otherwise a **Tests** section repeats the plan's `test_strategy`.
- **Reviewer notes**, from the review of record: the first round's review, replaced by each later round that judged the diff. If the first round came back unavailable, the section holds only a warning that automated review was unavailable, the reason (a provider error, unusable output, or "Review skipped because the run budget is exhausted (<cap>)."), and a request for manual review; the concern audit is then kept only in `runs.test_evidence`. (If the Reviewer could not be run at all, because its provider could not be built, say, the section reads "No review performed." with the default "(confidence: medium)" label and no "review unavailable" banner, and `runs.reviewer_output` stays NULL.) Otherwise it gives the Reviewer's summary and confidence, and, when a later round judged nothing, a ⚠️ note that the Coder's latest changes were not reviewed, and why. Each concern of the review of record is labelled. A testable concern reads *test coverage was added this round*, ❗ *no test was added for this*, or *test coverage unverified*, depending on the latest concern audit, which compares the suite's test count before and after the Coder's most recent completed feedback round. When the review of record came after that round, a testable concern it raised for the first time therefore carries the verdict about the earlier review's concerns. Any other concern reads *not verifiable by test*. When the testable concerns that round answered left the suite no bigger, a ❗ callout gives the test counts and asks for those cases to be checked by hand; when it grew, a ✅ note says so, adding that this confirms tests were added, not that they cover every concern. If the review of record did not approve, a human-review warning follows.
- When a re-run stopped part-way and its edits were undone, a note saying so: the PR holds the change as reviewed.
- **Plan deviations**: files the Coder changed outside the Planner's `files_to_touch`, leaving out those of an undone re-run.
- A footer with the run id, steps, tokens and cost.

No concern is presented as addressed; `TestPRHonesty` in `tests/test_concern_verification.py` keeps it that way.

---

## 7. The offline self-test (`python -m agent.github`)

Running the module with no arguments runs `_selftest()` — 39 checks, **no token and no network required**, exit code `0` on success. It is the proof that the robustness described above actually holds. It covers:

- **Repo-slug validation** — accepts `owner/repo`, rejects `noslash`, `a/b/c`, `/x`, `x/`, …
- **Webhook parsing** — parses an `opened` issue; ignores `edited`, PRs, and bot authors; extracts labels; confirms `to_task()` contains the title.
- **The REST client against a fake transport** — this is the centrepiece. A stateful fake transport simulates a primary-rate-limit `403` **then** a `200`, and the test asserts the client *retried*, *slept once*, and *returned the issue*. It then drives `create_pull_request` through both the happy path and a `422` → "adopt existing PR" path, checks that `update_pull_request` sends a `PATCH` with the new title and body, and checks a `401` whose error message must not **leak the token**.
- **The git helpers against a real temp repo** — `git init`, identity, an initial commit, `create_branch`, dirty/clean detection, `commit_all` returning `True` then `False`, `stage_all` removing a planted nested `.git`, and token redaction, the base64 credential included.
- **Git auth through the environment** — `git config --get-urlmatch` must read the credential header from `_auth_env`'s environment for the repository's URL and for no other, and the environment must forbid prompting.
- **A re-run push** — two runs against a local bare repository standing in for GitHub, each cloning afresh, so the second must replace the first's branch under the explicit lease; both must ignore a `pushInsteadOf` planted in the workspace's config.

Because the fake transport returns canned `_RawResponse`s and `sleep`/`now` are stubbed, all of this runs in about a second, offline. The pytest suites go further, still offline: `tests/test_github_rerun.py` (re-runs, header-only auth against a loopback `git http-backend` server, redaction, output that is not UTF-8, what staging does with planted repositories and with the files running the code writes), `tests/test_git_token_isolation.py` (the private push repository, and the transport limit on every command that carries the token) and `tests/test_exec_boundary.py` (hooks, filters, `ext::` remotes, system and global config, and the environment git children get).

### Three real bugs the self-test caught (worth remembering)

Writing the test *before* trusting the code paid off immediately:

1. **Unborn-branch crash.** `current_branch` originally used `git rev-parse --abbrev-ref HEAD`, which dies on a repo with no commits. Fixed by switching to `git branch --show-current`.
2. **PR detection via truthiness.** The webhook guard first checked `if issue.get("pull_request")` — but that field can be a falsy-ish empty object, so PRs slipped through. Fixed to `if "pull_request" in issue` (presence, not truthiness). The same fix was applied in `get_issue`.
3. **Zero-second backoff.** With a rate-limit `reset` equal to "now", `_retry_delay` correctly computed `0.0`, and `_wait` (correctly) doesn't sleep for `0` — but the test *asserted* a sleep happened. The test was tightened to use a future reset, confirming the wait-until-reset path actually waits.

---

## 8. Configuration

| Env var | Purpose | Default |
|---|---|---|
| `GITHUB_TOKEN` | PAT or GitHub App installation token. Required for any real API call or push; refreshing an adopted PR needs the same pull-request write access as opening one. | — |
| `GITHUB_API_URL` | Set for GitHub Enterprise (e.g. `https://ghe.example.com/api/v3`); trailing slashes are dropped. The git host is derived from it automatically. | `https://api.github.com` |
| `GIT_AUTHOR_NAME` | Committer name for the agent's commits. Not passed through by `docker-compose.yml`, on purpose: git reads it from its own environment, so set in the worker it would also override the identity a target repository's tests give their own fixture repositories. Set it in a `docker-compose.override.yml` if you need it. | `auto-swe-agent` |
| `GIT_AUTHOR_EMAIL` | Committer email for the agent's commits. Like `GIT_AUTHOR_NAME`, not passed through by `docker-compose.yml`. | `auto-swe-agent@users.noreply.github.com` |

All are loaded from `.env` at import time (via `python-dotenv` if installed), mirroring how `loop.py` bootstraps config. Git settings of your own (a proxy, a CA bundle) must come through the environment, since host-side git reads no system or global config (§5). Requirements on the worker host: git 2.31 or newer when a token is used, 2.32 or newer for `GIT_CONFIG_GLOBAL` to take effect, and a git with the May 2024 security fixes for the push copy (§5).

---

## 9. How to run it

```bash
# Offline self-test — no token, no network. Proves retries, rate-limit backoff,
# token redaction, webhook parsing, and the git helpers all work.
python -m agent.github

# Fetch a real issue and print it as the loop's task (needs GITHUB_TOKEN):
python -m agent.github --issue owner/repo#42
```

And the end-to-end shape in its minimal form. The orchestrator (`run_issue` in `workers/tasks.py`) runs a fuller version of this sequence, with planning, verification and review around the loop:

```python
from agent.github import GitHubClient, clone, create_branch, branch_for_issue, submit_changes
from agent.loop import ReActAgent

client = GitHubClient()                                   # reads GITHUB_TOKEN
issue  = client.get_issue("owner/repo", 42)

ws     = clone(issue.repo, "/tmp/work-42",
               base=client.get_default_branch(issue.repo))
branch = branch_for_issue(issue.number)                   # "agent/issue-42"
base   = create_branch(ws, branch)

ReActAgent(workspace=ws, auto_index=True).run(issue.to_task())   # the brain edits files

pr = submit_changes(ws, repo=issue.repo, branch=branch, base=base,
                    title=f"Fix #{issue.number}: {issue.title}",
                    body=f"Closes #{issue.number}.", client=client)
print(pr.html_url if pr else "no changes — nothing to propose")
```

### Registering the webhook (`scripts/setup_webhook.sh`)

```bash
bash scripts/setup_webhook.sh --repo owner/name --url https://<host>   # create, or update in place
bash scripts/setup_webhook.sh --repo owner/name --ping                 # expect a 204 delivery
bash scripts/setup_webhook.sh --repo owner/name --list                 # hooks, events, last delivery
bash scripts/setup_webhook.sh --repo owner/name --delete
```

The script subscribes the repository to `issues` events only, sends JSON, and sets `GITHUB_WEBHOOK_SECRET` as the HMAC secret; the URL must be HTTPS, and `/webhooks/github` is appended when it is missing. It is idempotent: a hook whose URL already ends in `/webhooks/github` is updated in place, so a rotated ngrok URL does not pile up dead hooks. It reads `GITHUB_TOKEN` (with `admin:repo_hook`, or classic `repo`, scope), `GITHUB_WEBHOOK_SECRET` and, for GitHub Enterprise, `GITHUB_API_URL` from the environment or `.env`, an exported value winning, and drops trailing slashes from the API URL as `agent/github.py` does. Neither secret is printed or put on a command line: curl reads the token from a header file only your user can read, in `$TMPDIR` and removed on exit, error or Ctrl-C, and the hook JSON, which holds the secret, from stdin. It needs `python3` and curl 7.55 or newer, and refuses an older curl before sending anything.

---

## 10. Next steps

The components this module was built to serve now exist and use it:

1. **`workers/tasks.py` — the orchestrator.** `run_issue` runs the end-to-end shape from §9 as a Celery job, with a Planner, an independent verification run and a Reviewer around the loop. It refuses a repository outside `AGENT_REPO_ALLOWLIST` before touching it, posts an acknowledgement and the plan on the issue (unless `COMMENT_ON_START` is off), shares one `Budget` across the three agents (all three check its caps before each model call) and enforces a wall-clock limit, returns `no_changes` when `submit_changes` has nothing to commit, and posts "Pull request opened" (or "updated", on a re-run), or the final status and reason, back on the issue. A run that fails before that point (fetching the issue, clone, branch, the sandbox, an exception from the Coder, or a failed submit) posts no final comment.
2. **`agent/sandbox.py` — Docker isolation.** With `USE_SANDBOX` on, every test run of the repository's code (the baseline, the Coder's `run_tests` and the verification runs) happens in a throwaway container with no network, a read-only root filesystem and resource limits, paused between commands. The default is off. Every host-side test run gets a copy of the environment with secret-looking variables removed (`_scrubbed_env` in `agent/loop.py`), and a run without the sandbox is refused while the worker can reach a Docker daemon, unless `ALLOW_UNSANDBOXED_RUNS` is set.
3. **`app/main.py` — the webhook receiver.** It verifies the HMAC signature, claims the delivery, calls `parse_webhook_event`, and enqueues `run_issue` for each actionable issue (see "How `app/main.py` calls it" in §6).

[workflow_webhook_to_pr.md](workflow_webhook_to_pr.md) follows one run through all of them.

What comes next for the GitHub layer itself is handling more than `issues` events: `parse_webhook_event` returns `None` for every other event type today. Two planned capabilities depend on that: recovering from failed CI runs via `check_suite` webhooks, and responding to pull-request review comments. Both need new event handling here and in `app/main.py`; updating the agent's existing branch and PR, which both also need, already works for re-runs (§6). The rest of the project's remaining work is listed under [What's next](../README.md#whats-next) in the README.
