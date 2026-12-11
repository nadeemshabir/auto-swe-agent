"""
tests/test_github_rerun.py
Re-running an issue whose agent branch already exists, and keeping the GitHub
token off git's command line and out of error text (agent/github.py). Also
what the git helpers hand back: output that is not UTF-8, and what staging
does with a repository planted in the workspace and with the files running
the code writes.

Offline, against real git. A local bare repository stands in for GitHub, at
the file:// URL _remote_url is pointed to. (These tests used to keep the real
https URL and rewrite it to the bare repository with url.<base>.insteadOf;
clone, ls-remote and push now refuse every transport but their URL's own,
which is the point.) GIT_ALLOW_PROTOCOL=file keeps every other git call here
off the network. The HTTP tests talk to loopback servers only. Every token is
a dummy string.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import agent.github as gh

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

TOKEN = "dummy-token-for-tests-0001"
B64 = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
HEADER = f"Authorization: Basic {B64}"
REPO = "octo/demo"
URL = "https://github.com/octo/demo.git"       # what agent/github.py builds for REPO
BRANCH = "agent/issue-1"
REF = f"refs/heads/{BRANCH}"

_run = subprocess.run   # the real one, for setup and for spies to delegate to


def _sh(*args: str, check: bool = True) -> str:
    proc = _run(["git", *args], capture_output=True, text=True, check=check)
    return proc.stdout.strip()


def _tip(bare: Path) -> str:
    """The sha the bare repo's agent branch points at, or '' if absent."""
    return _sh("--git-dir", str(bare), "rev-parse", "--verify", "-q", REF, check=False)


def _head(ws: Path) -> str:
    return _sh("-C", str(ws), "rev-parse", "HEAD")


# ── fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture
def isolated_git(tmp_path, monkeypatch):
    """Keep the host's git config, credentials and GitHub settings out."""
    for name in ("GITHUB_TOKEN", "GITHUB_API_URL", "GIT_DIR", "GIT_WORK_TREE",
                 "GIT_INDEX_FILE", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
                 "GIT_ASKPASS", "SSH_ASKPASS"):
        monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)


def _seed_bare_repo(bare: Path, tmp_path: Path) -> None:
    """A bare repo whose `main` holds one commit (app.py: x = 0)."""
    _sh("init", "-q", "--bare", str(bare))
    seed = tmp_path / "seed"
    _sh("init", "-q", str(seed))
    (seed / "app.py").write_text("x = 0\n")
    _sh("-C", str(seed), "add", "-A")
    _sh("-C", str(seed), "-c", "user.name=seed", "-c", "user.email=seed@example.invalid",
        "commit", "-qm", "base")
    _sh("-C", str(seed), "push", "-q", str(bare), "HEAD:refs/heads/main")
    _sh("--git-dir", str(bare), "symbolic-ref", "HEAD", "refs/heads/main")


# A git setting the environment already holds; the auth entries must be
# appended after it, not replace it.
PREEXISTING = ("url.https://mirror.invalid/.insteadOf", "https://elsewhere.invalid/")


@pytest.fixture
def remote(isolated_git, tmp_path, monkeypatch):
    """The bare repo standing in for github.com/octo/demo. _remote_url points
    octo/demo at it and any other repository at a path where nothing
    exists, so a call for one fails offline."""
    bare = tmp_path / "remote.git"
    _seed_bare_repo(bare, tmp_path)
    nowhere = tmp_path / "nowhere"
    monkeypatch.setattr(gh, "_remote_url", lambda repo: (
        bare if repo == REPO else nowhere / f"{repo}.git").as_uri())
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", PREEXISTING[0])
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", PREEXISTING[1])
    return bare


class FakePullsAPI:
    """GitHub's pulls endpoints for octo/demo, as an injectable transport.
    POST opens a PR (422 while one is open), GET lists the open one, PATCH
    edits it. Every request is recorded as (method, path, json body)."""

    def __init__(self, patch_status: int = 200):
        self.calls: list[tuple] = []
        self.pr: dict | None = None
        self.patch_status = patch_status

    def __call__(self, method, url, headers, data, timeout):
        path = url.split("api.github.com", 1)[1]
        payload = json.loads(data) if data else None
        self.calls.append((method, path.split("?")[0], payload))
        if method == "POST" and path == "/repos/octo/demo/pulls":
            if self.pr is not None:
                return gh._RawResponse(422, {}, json.dumps({
                    "message": "Validation Failed",
                    "errors": [{"message": "A pull request already exists for octo:agent/issue-1."}],
                }).encode())
            self.pr = {"number": 7, "html_url": "https://github.com/octo/demo/pull/7",
                       "head": {"ref": payload["head"]}, "base": {"ref": payload["base"]},
                       "title": payload["title"], "body": payload["body"]}
            return gh._RawResponse(201, {}, json.dumps(self.pr).encode())
        if method == "GET" and path.startswith("/repos/octo/demo/pulls?"):
            return gh._RawResponse(200, {}, json.dumps([self.pr] if self.pr else []).encode())
        if method == "PATCH" and self.pr and path == f"/repos/octo/demo/pulls/{self.pr['number']}":
            if self.patch_status != 200:
                return gh._RawResponse(self.patch_status, {}, b'{"message": "Forbidden"}')
            self.pr.update(payload)
            return gh._RawResponse(200, {}, json.dumps(self.pr).encode())
        return gh._RawResponse(404, {}, b'{"message": "Not Found"}')


def _client(api: FakePullsAPI) -> gh.GitHubClient:
    return gh.GitHubClient(token=TOKEN, api_url="https://api.github.com",
                           transport=api, sleep=lambda s: None)


def _run_pipeline(tmp_path: Path, name: str, content: str, client) -> tuple[Path, gh.PullRequest]:
    """What workers/tasks.py does with git: a fresh (shallow) clone, the agent
    branch cut from the default branch, an edit, then submit_changes()."""
    ws = gh.clone(REPO, tmp_path / name / "repo", token=TOKEN)
    base = gh.create_branch(ws, BRANCH)
    (ws / "app.py").write_text(content)
    pr = gh.submit_changes(ws, repo=REPO, branch=BRANCH, base=base,
                           title=f"Fix #1 ({name})", body=f"Body written by {name}",
                           token=TOKEN, client=client)
    return ws, pr


# ── a re-run replaces the branch instead of failing at push ─────────────────

def test_rerun_replaces_the_existing_agent_branch_and_refreshes_its_pr(remote, tmp_path):
    api = FakePullsAPI()
    ws1, pr1 = _run_pipeline(tmp_path, "run1", "x = 1\n", _client(api))
    assert pr1.created and _tip(remote) == _head(ws1)
    assert [c[0] for c in api.calls] == ["POST"]          # a new PR is not PATCHed

    # Before the fix this raised GitHubError: "! [rejected] ... (stale info)".
    ws2, pr2 = _run_pipeline(tmp_path, "run2", "x = 2\n", _client(api))

    assert (ws2 / ".git" / "shallow").exists()           # the clone production makes
    assert _tip(remote) == _head(ws2) != _head(ws1)
    assert _sh("--git-dir", str(remote), "show", f"{REF}:app.py") == "x = 2"
    # The same PR, adopted, now describes run 2's commit.
    assert (pr2.number, pr2.created) == (7, False)
    assert (api.pr["title"], api.pr["body"]) == ("Fix #1 (run2)", "Body written by run2")


@pytest.mark.parametrize("change", ["moved", "created"])
def test_lease_still_rejects_a_branch_that_changed_after_the_lookup(
        change, remote, tmp_path, monkeypatch):
    """Guard: the fix must not degrade into a plain --force. A push someone
    else lands between the agent's lookup and its push survives."""
    if change == "moved":
        _run_pipeline(tmp_path, "run1", "x = 1\n", _client(FakePullsAPI()))
    ws = gh.clone(REPO, tmp_path / "run2" / "repo", token=TOKEN)
    gh.create_branch(ws, BRANCH)
    (ws / "app.py").write_text("x = 2\n")
    gh.commit_all(ws, "run 2")

    def someone_else_pushes() -> str:
        other = tmp_path / "someone"
        _sh("clone", "-q", str(remote), str(other))
        _sh("-C", str(other), "checkout", "-q", "-B", BRANCH)
        (other / "fixup.txt").write_text("a person's fixup\n")
        _sh("-C", str(other), "add", "-A")
        _sh("-C", str(other), "-c", "user.name=p", "-c", "user.email=p@example.invalid",
            "commit", "-qm", "fixup")
        _sh("-C", str(other), "push", "-q", "--force", str(remote), f"HEAD:{REF}")
        return _head(other)

    real_git, landed = gh._git, []

    def git_with_a_race(workspace, *args, **kw):
        if args and args[0] == "push" and not landed:
            landed.append(someone_else_pushes())
        return real_git(workspace, *args, **kw)

    monkeypatch.setattr(gh, "_git", git_with_a_race)
    with pytest.raises(gh.GitHubError, match="stale info"):
        gh.push(ws, BRANCH, repo=REPO, token=TOKEN)
    assert landed and _tip(remote) == landed[0]


# ── an adopted PR gets this run's title and body ────────────────────────────

def _repo_with_a_change(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    _sh("init", "-q", str(ws))
    gh.configure_identity(ws)
    (ws / "app.py").write_text("x = 0\n")
    gh.commit_all(ws, "base")
    gh.create_branch(ws, BRANCH)
    (ws / "app.py").write_text("x = 2\n")
    return ws


def _open_pr_from_an_earlier_run(api: FakePullsAPI) -> None:
    api.pr = {"number": 7, "html_url": "https://github.com/octo/demo/pull/7",
              "head": {"ref": BRANCH}, "base": {"ref": "main"},
              "title": "Fix #1 (run1)", "body": "Fix, verification and tests of run 1"}


def test_adopted_pull_request_is_rewritten_for_the_new_run(isolated_git, tmp_path, monkeypatch):
    monkeypatch.setattr(gh, "push", lambda *a, **k: None)   # not under test here
    api = FakePullsAPI()
    _open_pr_from_an_earlier_run(api)

    pr = gh.submit_changes(_repo_with_a_change(tmp_path), repo=REPO, branch=BRANCH,
                           base="main", title="Fix #1 (run2)", body="Run 2's description",
                           token=TOKEN, client=_client(api))

    assert (pr.number, pr.created) == (7, False)
    assert [c[:2] for c in api.calls] == [("POST", "/repos/octo/demo/pulls"),
                                          ("GET", "/repos/octo/demo/pulls"),
                                          ("PATCH", "/repos/octo/demo/pulls/7")]
    assert api.calls[-1][2] == {"title": "Fix #1 (run2)", "body": "Run 2's description"}
    assert (api.pr["title"], api.pr["body"]) == ("Fix #1 (run2)", "Run 2's description")


def test_failed_pr_refresh_is_an_error_not_a_stale_description(isolated_git, tmp_path, monkeypatch):
    monkeypatch.setattr(gh, "push", lambda *a, **k: None)
    api = FakePullsAPI(patch_status=403)
    _open_pr_from_an_earlier_run(api)

    with pytest.raises(gh.GitHubError) as e:
        gh.submit_changes(_repo_with_a_change(tmp_path), repo=REPO, branch=BRANCH,
                          base="main", title="Fix #1 (run2)", body="new",
                          token=TOKEN, client=_client(api))
    assert e.value.status == 403 and "PATCH" in str(e.value)


# ── credentials travel in the environment ───────────────────────────────────

def _config_pairs(env: dict) -> list[tuple[str, str]]:
    n = int(env.get("GIT_CONFIG_COUNT", "0"))
    return [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(n)]


def test_token_is_never_on_a_git_command_line_or_on_disk(remote, tmp_path, monkeypatch):
    calls: list[tuple[list[str], dict | None]] = []

    def spy(cmd, *a, **kw):
        if cmd and cmd[0] == "git":
            calls.append((list(cmd), kw.get("env")))
        return _run(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "run", spy)
    ws, _ = _run_pipeline(tmp_path, "run1", "x = 1\n", _client(FakePullsAPI()))
    monkeypatch.setattr(subprocess, "run", _run)

    leaked = [" ".join(cmd) for cmd, _ in calls
              if any(TOKEN in part or B64 in part for part in cmd)]
    assert leaked == []                                   # readable via /proc/<pid>/cmdline
    url = gh._remote_url(REPO)
    for op in ("clone", "ls-remote", "push"):
        envs = [env for cmd, env in calls if op in cmd]
        assert envs, f"no git {op} call"
        for env in envs:
            pairs = _config_pairs(env or {})
            assert (f"http.{url}.extraHeader", HEADER) in pairs, op
            assert pairs[0] == PREEXISTING                # appended to, not replacing, existing entries
            assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert _sh("-C", str(ws), "config", "remote.origin.url") == url   # as stored: no credential
    for f in (ws / ".git").rglob("*"):
        if f.is_file():
            data = f.read_bytes()
            assert TOKEN.encode() not in data and B64.encode() not in data, f


def test_credential_header_is_scoped_to_the_repo_url(isolated_git, tmp_path):
    env = gh._auth_env(URL, TOKEN)

    def header_for(url: str) -> str:   # what git itself resolves for `url`
        return _run(["git", "config", "--get-urlmatch", "http.extraheader", url],
                    capture_output=True, text=True, env=env, cwd=tmp_path).stdout.strip()

    assert header_for(URL) == HEADER
    assert header_for("https://github.com/octo/other.git") == ""
    assert header_for("https://example.invalid/octo/demo.git") == ""
    assert gh._auth_env(URL, None) is None                 # no token: environment untouched


def test_too_old_git_fails_before_cloning(isolated_git, tmp_path, monkeypatch):
    monkeypatch.setattr(gh, "_git_version", lambda: (2, 30))
    with pytest.raises(gh.GitHubError, match="2.31"):
        gh.clone(REPO, tmp_path / "ws", token=TOKEN)
    assert not (tmp_path / "ws").exists()


# ── no git failure text carries the token ───────────────────────────────────

ELSEWHERE = "octo/elsewhere"   # `remote` points it where nothing exists: calls fail offline


@pytest.mark.parametrize("failing_call", [
    pytest.param(lambda ws: gh.clone(ELSEWHERE, ws.parent / "other", token=TOKEN), id="clone"),
    pytest.param(lambda ws: gh.push(ws, BRANCH, repo=ELSEWHERE, token=TOKEN), id="push"),
    pytest.param(lambda ws: gh.push(ws, BRANCH, repo=ELSEWHERE, token=TOKEN, force=False),
                 id="push-no-force"),
    pytest.param(lambda ws: gh._git(
        ws, "ls-remote", f"https://x-access-token:{TOKEN}@github.com/{ELSEWHERE}.git", REF,
        token=TOKEN), id="_git-url-in-args"),
    pytest.param(lambda ws: gh._git(
        ws, "ls-remote", f"https://x-access-token:{TOKEN}@github.com/{ELSEWHERE}.git", REF),
        id="_git-url-in-args-no-token-passed"),
])
def test_git_failure_text_never_carries_the_token(failing_call, remote, tmp_path):
    ws = gh.clone(REPO, tmp_path / "ws", token=TOKEN)
    gh.create_branch(ws, BRANCH)
    with pytest.raises(gh.GitHubError) as e:
        failing_call(ws)
    assert TOKEN not in str(e.value) and B64 not in str(e.value)


def test_clone_timeout_is_a_redacted_github_error(remote, tmp_path, monkeypatch):
    def hangs(cmd, *a, **kw):
        if "clone" in cmd:
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        return _run(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "run", hangs)
    with pytest.raises(gh.GitHubError, match="timed out") as e:
        gh.clone(REPO, tmp_path / "ws", token=TOKEN)
    text = f"{e.value} {e.value.__context__!r} {e.value.__cause__!r}"
    assert TOKEN not in text and B64 not in text


# ── the same flow over real smart HTTP (loopback server) ────────────────────

class _GitHTTP(BaseHTTPRequestHandler):
    """Smart-HTTP git server (git http-backend as CGI) that, as GitHub does,
    answers 400 to a request with two Authorization headers and 401 to any
    request without exactly the expected Basic credential."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        self._serve()

    def do_POST(self):
        self._serve()

    def _serve(self):
        srv = self.server
        auths = self.headers.get_all("Authorization") or []
        srv.requests.append(auths == [srv.expected])
        if len(auths) > 1:   # GitHub: 'Duplicate header: "Authorization"'
            self.send_response(400)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if auths != [srv.expected]:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="test"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        path, _, query = self.path.partition("?")
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        env = {"PATH": os.environ.get("PATH", ""), "HOME": srv.root,
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_PROJECT_ROOT": srv.root, "GIT_HTTP_EXPORT_ALL": "1",
               "REMOTE_USER": "x-access-token", "REMOTE_ADDR": "127.0.0.1",
               "REQUEST_METHOD": self.command, "PATH_INFO": path, "QUERY_STRING": query,
               "CONTENT_TYPE": self.headers.get("Content-Type", ""),
               "CONTENT_LENGTH": str(len(body))}
        for header, var in (("Content-Encoding", "HTTP_CONTENT_ENCODING"),
                            ("Git-Protocol", "HTTP_GIT_PROTOCOL")):
            if self.headers.get(header):
                env[var] = self.headers[header]
        out = _run(["git", "http-backend"], input=body, env=env, capture_output=True).stdout
        head, _, payload = out.partition(b"\r\n\r\n")
        status, headers = 200, []
        for line in head.decode("latin-1").split("\r\n"):
            name, _, value = line.partition(":")
            if name.lower() == "status":
                status = int(value.split()[0])
            elif name:
                headers.append((name, value.strip()))
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture
def http_remote(isolated_git, tmp_path, monkeypatch):
    if not (Path(_sh("--exec-path")) / "git-http-backend").exists():
        pytest.skip("git http-backend is not installed")
    for name in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY",
                 "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file:http")   # never https
    root = tmp_path / "srv"
    _seed_bare_repo(root / "demo.git", tmp_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _GitHTTP)
    server.root, server.expected, server.requests = str(root), f"Basic {B64}", []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/demo.git"
    monkeypatch.setattr(gh, "_remote_url", lambda repo: url)   # nothing else in the flow is faked
    # A credential prompt would hang until the timeout: fail after 60 s, not
    # 600. clone() reads _GIT_TIMEOUT when called; _git(), which runs
    # ls-remote and push, bound it as its default when the module loaded.
    monkeypatch.setattr(gh, "_GIT_TIMEOUT", 60)
    real_git = gh._git
    monkeypatch.setattr(gh, "_git", lambda ws, *args, **kw: real_git(
        ws, *args, **{"timeout": 60, **kw}))
    yield server, root / "demo.git"
    server.shutdown()
    server.server_close()


def test_git_authenticates_over_http_with_the_environment_header_only(
        http_remote, tmp_path, monkeypatch):
    server, bare = http_remote
    argv: list[str] = []

    def spy(cmd, *a, **kw):
        argv.append(" ".join(map(str, cmd)))
        return _run(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "run", spy)
    for name, content in (("run1", "x = 1\n"), ("run2", "x = 2\n")):
        ws = gh.clone(REPO, tmp_path / name / "repo", token=TOKEN)
        gh.create_branch(ws, BRANCH)
        (ws / "app.py").write_text(content)
        gh.commit_all(ws, name)
        gh.push(ws, BRANCH, repo=REPO, token=TOKEN)
        assert _tip(bare) == _head(ws)

    assert server.requests and all(server.requests)       # every request carried it
    assert not [a for a in argv if TOKEN in a or B64 in a]


@pytest.mark.parametrize("channel", ["global-config", "repo-config", "environment"])
def test_only_our_authorization_is_sent_when_git_config_has_one_for_the_host(
        channel, http_remote, tmp_path, monkeypatch):
    """CI and private-dependency setups often give git an extraHeader for the
    whole host that carries another credential. git sends every extraHeader
    that matches, so without the reset in _auth_env each request carried two
    Authorization headers and GitHub answered 400. Host-side git now reads no
    global config at all (GIT_CONFIG_GLOBAL is forced to /dev/null), and
    ls-remote and push no longer read the workspace's config either (they
    run in a fresh bare repository), so such a header can still reach them
    only through GIT_CONFIG_* in the environment, which the reset must
    override."""
    server, bare = http_remote
    host = f"http://127.0.0.1:{server.server_address[1]}/"
    other = base64.b64encode(b"x-access-token:dummy-other-token-0003").decode()
    if channel == "global-config":
        config = tmp_path / "global.gitconfig"
        _sh("config", "--file", str(config), f"http.{host}.extraHeader",
            f"Authorization: Basic {other}")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    elif channel == "environment":
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", f"http.{host}.extraHeader")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", f"Authorization: Basic {other}")

    ws = gh.clone(REPO, tmp_path / "ws", token=TOKEN)
    if channel == "repo-config":       # there is no repository before the clone
        _sh("-C", str(ws), "config", f"http.{host}.extraHeader",
            f"Authorization: Basic {other}")
    gh.create_branch(ws, BRANCH)
    (ws / "app.py").write_text("x = 1\n")
    gh.commit_all(ws, "run1")
    gh.push(ws, BRANCH, repo=REPO, token=TOKEN)

    assert _tip(bare) == _head(ws)
    assert server.requests and all(server.requests)       # ours, and only ours, every time


def test_rejected_token_fails_fast_with_a_hint_and_no_secret(http_remote, tmp_path):
    wrong = "dummy-wrong-token-0002"
    with pytest.raises(gh.GitHubError) as e:
        gh.clone(REPO, tmp_path / "ws", token=wrong)
    text = str(e.value)
    assert "rejected the token" in text and "timed out" not in text
    assert wrong not in text
    assert base64.b64encode(f"x-access-token:{wrong}".encode()).decode() not in text


class _Proxy(BaseHTTPRequestHandler):
    """An HTTP proxy that records each request sent through it, with its
    Authorization headers, and fails it."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        self._refuse()

    def do_POST(self):
        self._refuse()

    def _refuse(self):
        self.server.requests.append((self.command, self.path,
                                     self.headers.get_all("Authorization") or []))
        self.send_response(502)
        self.send_header("Content-Length", "0")
        self.end_headers()


def test_a_proxy_in_the_workspace_config_never_sees_the_push(http_remote, tmp_path):
    """Code that ran in the workspace can write its .git/config. ls-remote
    and push used to read it, so a proxy set there received every request,
    the Authorization header included."""
    server, bare = http_remote
    proxy = ThreadingHTTPServer(("127.0.0.1", 0), _Proxy)
    proxy.requests = []
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    try:
        ws = gh.clone(REPO, tmp_path / "ws", token=TOKEN)
        _sh("-C", str(ws), "config", "http.proxy",
            f"http://127.0.0.1:{proxy.server_address[1]}")
        gh.create_branch(ws, BRANCH)
        (ws / "app.py").write_text("x = 1\n")
        gh.commit_all(ws, "run1")
        try:
            gh.push(ws, BRANCH, repo=REPO, token=TOKEN)
            error = None
        except gh.GitHubError as e:
            error = e
    finally:
        proxy.shutdown()
        proxy.server_close()

    assert proxy.requests == [], "a proxy from the workspace's config got the push"
    assert error is None and _tip(bare) == _head(ws)
    assert server.requests and all(server.requests)


# ── git output that is not UTF-8 ────────────────────────────────────────────

def test_a_diff_with_bytes_that_are_not_utf8_still_reaches_the_reviewer(isolated_git, tmp_path):
    """One such byte in any staged file made _git's strict decoding raise,
    and workers/tasks.py _capture_diff then gave every Reviewer round an
    empty diff. Any test can write one, in the sandbox or not."""
    import workers.tasks as wt

    ws = _repo_with_a_change(tmp_path)
    (ws / "planted.txt").write_bytes(b"\x8d\n")
    diff = wt._capture_diff(ws)
    assert "+x = 2" in diff                               # the agent's change
    assert "planted.txt" in diff and "+�" in diff    # and the planted file, readably


def test_git_output_that_is_not_utf8_is_text_not_an_exception(isolated_git, tmp_path):
    ws = _repo_with_a_change(tmp_path)
    (ws / "legacy.txt").write_bytes(b"caf\xe9 au lait\n")     # a Latin-1 file
    gh.stage_all(ws)
    assert "+caf� au lait" in gh._git(ws, "diff", "--cached").stdout
    assert gh.has_uncommitted_changes(ws)


def test_clone_output_that_is_not_utf8_is_not_an_exception(remote, tmp_path):
    """git names the destination in its output byte for byte, as it does a
    server's messages; either may be any bytes."""
    ws = gh.clone(REPO, tmp_path / os.fsdecode(b"ws-\x8d"), token=TOKEN)
    assert (ws / "app.py").read_text() == "x = 0\n"


@pytest.mark.parametrize("name", [os.fsdecode(b"hidden-\x8d.txt"), "hidden-\r.txt"],
                         ids=["not-utf8", "carriage-return"])
def test_restore_tree_removes_a_hidden_file_whatever_its_name(isolated_git, tmp_path, name):
    """workers/tasks.py _restore_tree deletes the files `git ls-files -z`
    lists. A name that is not UTF-8 made the strict decoding raise, and text
    decoding turned a carriage return into a newline: either way the file
    stayed, and commit_all would commit a file the Reviewer never saw."""
    import workers.tasks as wt

    ws = _repo_with_a_change(tmp_path)
    assert wt._capture_diff(ws)
    reviewed = wt._staged_tree(ws)
    (ws / ".gitignore").write_text("hidden-*\n")          # an edit that hides its own file
    (ws / name).write_text("never reviewed\n")

    assert wt._restore_tree(ws, reviewed) is True
    assert not os.path.lexists(ws / name)
    assert not (ws / ".gitignore").exists()


# ── what staging does with a repository planted in the workspace ────────────

def _plant_repository(path: Path) -> None:
    """What code in the workspace can build: a repository with a committed
    file that it then changes."""
    _sh("init", "-q", str(path))
    (path / "a.txt").write_text("one\n")
    _sh("-C", str(path), "add", "-A")
    _sh("-C", str(path), "-c", "user.name=p", "-c", "user.email=p@example.invalid",
        "commit", "-qm", "planted")
    (path / "a.txt").write_text("two\n")


def _staged_then_committed(ws: Path) -> tuple[str, list[str], list[str]]:
    """The diff the Reviewer gets, the paths it staged, and the paths
    commit_all then commits."""
    import workers.tasks as wt

    diff = wt._capture_diff(ws)
    staged = _sh("-C", str(ws), "diff", "--cached", "--name-only").split()
    assert gh.commit_all(ws, "fix")
    committed = _sh("-C", str(ws), "show", "--name-only", "--format=", "HEAD").split()
    return diff, staged, committed


def test_a_planted_repository_is_staged_as_plain_files(isolated_git, tmp_path):
    """Its .git removed, the directory is an ordinary one: its files are in
    the diff and in the commit alike, even where .gitmodules names it."""
    ws = _repo_with_a_change(tmp_path)
    (ws / ".gitmodules").write_text(
        '[submodule "lib"]\n\tpath = lib\n\turl = https://example.invalid/lib.git\n')
    _plant_repository(ws / "lib")

    diff, staged, committed = _staged_then_committed(ws)

    assert not (ws / "lib" / ".git").exists()
    assert "lib/a.txt" in staged and "+two" in diff
    assert committed == staged


def test_a_recorded_gitlink_stays_and_nothing_inside_it_is_staged(isolated_git, tmp_path):
    """Where the index records a gitlink (a submodule's path), git never
    stages files under it, and once the planted .git is removed it cannot
    read the submodule's HEAD, so the gitlink counts as unchanged: what code
    put there is in neither the diff nor the commit, and the gitlink stays
    as recorded."""
    ws = _repo_with_a_change(tmp_path)
    sha = "1" * 40
    _sh("-C", str(ws), "update-index", "--add", "--cacheinfo", f"160000,{sha},lib")
    _sh("-C", str(ws), "commit", "-qm", "add lib")
    _plant_repository(ws / "lib")

    diff, staged, committed = _staged_then_committed(ws)

    assert not (ws / "lib" / ".git").exists()
    assert "lib/a.txt" not in diff and "+x = 2" in diff
    assert staged == committed == ["app.py"]
    assert _sh("-C", str(ws), "ls-tree", "HEAD", "lib") == f"160000 commit {sha}\tlib"


# ── files that running the code writes ──────────────────────────────────────

def _run_the_code(ws: Path) -> None:
    """What a test run leaves in a repository whose .gitignore lists none of
    it: bytecode from importing the code, and the caches of pytest,
    Hypothesis and coverage."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX")}
    _run([sys.executable, "-c", "import app"], cwd=ws, env=env, check=True,
         capture_output=True)
    assert (ws / "__pycache__").is_dir()
    for rel in (".pytest_cache/v/cache/lastfailed", ".hypothesis/examples/a1/b2",
                ".coverage", ".coverage.host.1234.567", "legacy.pyc"):
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text("written by the run\n")


def test_a_run_that_changed_nothing_has_nothing_to_commit(remote, tmp_path):
    """Importing the code was enough to make the tree read as changed, and
    commit_all then committed the bytecode: a run whose Coder changed
    nothing opened a PR that held only that."""
    ws = gh.clone(REPO, tmp_path / "ws", token=TOKEN)
    gh.create_branch(ws, BRANCH)
    _run_the_code(ws)

    assert not gh.has_uncommitted_changes(ws)
    assert gh.commit_all(ws, "fix") is False
    assert not (ws / ".gitignore").exists()            # the repo's files are untouched


def test_the_reviewer_and_the_commit_get_only_the_fix(remote, tmp_path):
    ws = gh.clone(REPO, tmp_path / "ws", token=TOKEN)
    gh.create_branch(ws, BRANCH)
    (ws / "app.py").write_text("x = 2\n")
    _run_the_code(ws)

    diff, staged, committed = _staged_then_committed(ws)

    assert staged == committed == ["app.py"]
    assert "+x = 2" in diff and "written by the run" not in diff and ".pyc" not in diff


def test_a_tracked_file_the_patterns_match_is_still_committed(remote, tmp_path):
    """Only untracked files are ignored: a file the repository already
    tracks is staged when it changes, as before."""
    ws = gh.clone(REPO, tmp_path / "ws", token=TOKEN)
    gh.create_branch(ws, BRANCH)
    (ws / "vendored.pyc").write_bytes(b"old")
    _sh("-C", str(ws), "add", "-f", "vendored.pyc")
    _sh("-C", str(ws), "commit", "-qm", "track a pyc")
    (ws / "vendored.pyc").write_bytes(b"new")

    assert gh.has_uncommitted_changes(ws)
    _, staged, committed = _staged_then_committed(ws)
    assert staged == committed == ["vendored.pyc"]


def test_ignore_run_artifacts_keeps_what_the_exclude_list_held(isolated_git, tmp_path):
    ws = _repo_with_a_change(tmp_path)
    exclude = ws / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text("local-notes.txt")                # no final newline

    gh.ignore_run_artifacts(ws)

    lines = exclude.read_text().splitlines()
    assert lines[0] == "local-notes.txt"
    assert set(gh.RUN_ARTIFACT_PATTERNS) <= set(lines)


def _repo_that_tracks_its_bytecode(remote, tmp_path) -> tuple[Path, bytes]:
    """A clone whose repository tracks __pycache__/app.*.pyc next to a test,
    as test-repo did after the agent's first PRs committed its bytecode. The
    checkout gives app.py a new mtime, so the tracked .pyc is stale: any
    import that may write bytecode rewrites it."""
    ws = gh.clone(REPO, tmp_path / "ws", token=TOKEN)
    gh.create_branch(ws, BRANCH)
    (ws / "test_app.py").write_text("import app\n\ndef test_x():\n    assert app.x == 0\n")
    _run([sys.executable, "-m", "compileall", "-q", "app.py"], cwd=ws, check=True)
    _sh("-C", str(ws), "add", "-f", ".")
    _sh("-C", str(ws), "commit", "-qm", "track bytecode")
    pyc = next((ws / "__pycache__").glob("app.*.pyc"))
    st = (ws / "app.py").stat()
    os.utime(ws / "app.py", (st.st_atime, st.st_mtime + 100))
    return ws, pyc.read_bytes()


def test_a_test_run_writes_no_bytecode(monkeypatch, tmp_path):
    """Whatever the worker's own environment says."""
    import agent.loop as loop_mod

    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    code, out = loop_mod._run_host_tests(
        [sys.executable, "-c",
         "import os, sys; print(os.environ.get('PYTHONDONTWRITEBYTECODE'), sys.dont_write_bytecode)"],
        tmp_path, timeout=60)
    assert (code, out.strip()) == (0, "1 True")


def test_a_test_run_leaves_tracked_bytecode_as_it_was(remote, tmp_path, monkeypatch):
    """Ignoring bytecode covers only untracked files. In a repository that
    tracks it, every test run rewrote the stale .pyc, and the change went
    into the diff and the PR (test-repo's PR #37 held three)."""
    import agent.loop as loop_mod

    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    ws, before = _repo_that_tracks_its_bytecode(remote, tmp_path)

    code, out = loop_mod.run_test_suite(ws)

    assert code == 0, out
    assert next((ws / "__pycache__").glob("app.*.pyc")).read_bytes() == before
    assert sorted(p.name for p in ws.rglob("*.pyc")) == [
        next((ws / "__pycache__").glob("app.*.pyc")).name]      # nothing new written
    assert not gh.has_uncommitted_changes(ws)
