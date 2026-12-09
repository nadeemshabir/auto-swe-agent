"""
tests/test_exec_boundary.py
The boundary between untrusted code and the worker host.

Nothing a repository puts in the workspace, and nothing code run from it puts
there (in the sandbox, or on the host with the sandbox off), may make the
worker run a command; and no child process the worker starts may carry its
secrets. Each section covers one way that used to happen:

  - host-side `git add -A` ran a filter driver from a NESTED repository
    planted in the workspace (agent.github.stage_all);
  - a process left running in the sandbox could act while the host worked
    on the workspace (agent.sandbox freezes the container between commands,
    and reports one it can neither freeze nor stop);
  - host-side git inherited the worker's whole environment
    (agent/envscrub.py, agent.github._git_env);
  - host-side git read system and global config and attributes;
  - the Coder's file tools could write .git/config, or create a nested
    repository, and so make host-side git run a command;
  - search_code and the indexers followed symlinks out of the workspace.

Also: a sandbox run counts as timed out only when its time limit ran out
(an out-of-memory kill is a failed run, not no result), and a FIFO or a
sparse file planted in the workspace must not hang or exhaust the host-side
tools that read it.

Offline: real git on temporary repositories, and a fake docker CLI for the
sandbox. Every secret is a dummy string.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import signal
import stat
import subprocess
import tracemalloc
from pathlib import Path
from types import SimpleNamespace

import pytest

import agent.github as gh
import agent.localize as localize_mod
import agent.loop as loop_mod
import agent.repomap as repomap_mod
import agent.retrieval as retrieval_mod
import agent.sandbox as sandbox_mod
from agent.loop import ToolError, default_tools
from agent.sandbox import Sandbox, SandboxError

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_run = subprocess.run   # the real one, for setup and for spies to delegate to

TOKEN = "dummy-ghp-BOUNDARY-0001"
SECRETS = {
    "GITHUB_TOKEN": TOKEN,
    "ANTHROPIC_API_KEY": "dummy-anthropic-BOUNDARY-0002",
    "GEMINI_API_KEY": "dummy-gemini-BOUNDARY-0003",
    "GITHUB_WEBHOOK_SECRET": "dummy-webhook-BOUNDARY-0004",
    "AGENT_API_TOKEN": "dummy-api-BOUNDARY-0005",
    "DATABASE_URL": "postgresql://u:dummy-db-BOUNDARY-0006@h/db",
    "REDIS_URL": "redis://:dummy-redis-BOUNDARY-0007@h:6379/0",
    "MY_SERVICE_PASSWORD": "dummy-pattern-BOUNDARY-0008",
}


# ── helpers ──────────────────────────────────────────────────────────────────

@pytest.fixture
def host(tmp_path, monkeypatch):
    """A worker-like environment: dummy secrets set, a private HOME, and none
    of the git variables that would hide what host-side git reads by itself
    (no GIT_CONFIG_NOSYSTEM / GIT_CONFIG_GLOBAL: the code must set those)."""
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CONFIG_PARAMETERS",
                 "GIT_CONFIG_COUNT", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL",
                 "GIT_CONFIG_SYSTEM", "GIT_ALLOW_PROTOCOL", "GITHUB_API_URL",
                 "XDG_CONFIG_HOME", "GIT_ASKPASS", "SSH_ASKPASS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


def _setup_env() -> dict:
    """For the tests' own git setup commands: no host config at all."""
    return {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}


def _git(*args: str, cwd=None, check: bool = True) -> str:
    proc = _run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                 "-c", "core.hooksPath=/dev/null", *args],
                cwd=cwd, env=_setup_env(), capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise AssertionError(f"git {args}: {proc.stderr}")
    return proc.stdout.strip()


def _repo(path: Path) -> Path:
    """A repository with one commit (app.py), as a clone leaves it."""
    _git("init", "-q", str(path))
    _git("-C", str(path), "config", "user.name", "t")          # as clone() does
    _git("-C", str(path), "config", "user.email", "t@example.invalid")
    (path / "app.py").write_text("x = 0\n")
    _git("-C", str(path), "add", "-A")
    _git("-C", str(path), "commit", "-qm", "base")
    return path


def _filter(marker: Path) -> str:
    """A clean filter that records each run (and passes content through)."""
    return f"sh -c 'echo ran >> {marker}; cat'"


def _runs(marker: Path) -> int:
    return marker.read_text().count("ran") if marker.exists() else 0


def _dirty(path: Path, text: str) -> None:
    """Rewrite a tracked file with same-size content and a later mtime, so git
    must compare content, which is when a clean filter runs."""
    path.write_text(text)
    st = path.stat()
    os.utime(path, (st.st_atime + 5, st.st_mtime + 5))


def _nested_repo(path: Path, marker: Path) -> Path:
    """What code in the sandbox can build anywhere in /work but /work/.git: a
    repository whose own config defines a filter driver applied to every
    file, with a modified tracked file."""
    _repo(path)
    (path / "a.txt").write_text("one\n")
    _git("-C", str(path), "add", "-A")
    _git("-C", str(path), "commit", "-qm", "s")
    _git("-C", str(path), "config", "filter.x.clean", _filter(marker))
    (path / ".git" / "info" / "attributes").write_text("* filter=x\n")
    _dirty(path / "a.txt", "two\n")
    return path


# ═════════════════════════════════════════════════════════════════════════════
# No nested repository is left for host-side `git add` to step into
# ═════════════════════════════════════════════════════════════════════════════

def test_commit_all_runs_no_filter_from_a_nested_repository(host, tmp_path):
    marker = tmp_path / "filter.log"
    ws = _repo(tmp_path / "ws")
    _nested_repo(ws / "sub", marker)
    gh._git(ws, "add", "-A")       # an earlier stage recorded sub as a gitlink
    assert _runs(marker) == 0

    assert gh.commit_all(ws, "fix") is True

    assert _runs(marker) == 0, "the nested repository's filter ran on the host"
    assert not (ws / "sub" / ".git").exists()
    assert (ws / ".git").is_dir()


def test_a_populated_submodule_gitlink_runs_no_filter(host, tmp_path):
    """The repo already records a submodule; code in the sandbox fills its
    path with a repository whose HEAD names the recorded commit. The first
    host-side `git add -A` used to run its filter."""
    marker = tmp_path / "filter.log"
    ws = _repo(tmp_path / "ws")
    sha = "1" * 40
    _git("-C", str(ws), "update-index", "--add", "--cacheinfo", f"160000,{sha},lib")
    _git("-C", str(ws), "commit", "-qm", "add lib")
    _nested_repo(ws / "lib", marker)
    (ws / "lib" / ".git" / "HEAD").write_text(sha + "\n")
    (ws / "app.py").write_text("x = 1\n")

    assert gh.commit_all(ws, "fix") is True

    assert _runs(marker) == 0, "the populated submodule's filter ran on the host"
    assert not (ws / "lib" / ".git").exists()
    assert _git("-C", str(ws), "ls-files", "-s", "lib").startswith(f"160000 {sha}")


def test_capture_diff_then_submit_changes_runs_no_nested_filter(host, tmp_path, monkeypatch):
    """The production sequence of a run: the orchestrator stages and diffs
    for the Reviewer (workers.tasks._capture_diff), then submit_changes
    commits and pushes."""
    import workers.tasks as wt

    marker = tmp_path / "filter.log"
    ws = _repo(tmp_path / "ws")
    _nested_repo(ws / "sub", marker)
    (ws / "app.py").write_text("x = 1\n")
    assert wt._capture_diff(ws)

    class Client:
        def create_pull_request(self, repo, *, head, base, title, body, draft):
            return gh.PullRequest(number=7, html_url="u", head=head, base=base, created=True)

    monkeypatch.setattr(gh, "push", lambda *a, **k: None)   # not under test here
    pr = gh.submit_changes(ws, repo="octo/demo", branch="agent/issue-1", base="main",
                           title="Fix #1", body="b", token=TOKEN, client=Client())

    assert pr is not None and pr.number == 7
    assert _runs(marker) == 0, "a nested repository's filter ran on the host"


def test_stage_all_removes_every_nested_git_entry_and_nothing_else(host, tmp_path, caplog):
    ws = _repo(tmp_path / "ws")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("not the workspace's\n")
    (ws / "a" / "b" / "c").mkdir(parents=True)
    (ws / "a" / "b" / "c" / ".git").mkdir()                     # deep directory
    (ws / "a" / "b" / "c" / ".git" / "config").write_text("[core]\n")
    (ws / "gitfile").mkdir()
    (ws / "gitfile" / ".git").write_text("gitdir: ../elsewhere\n")   # a gitfile
    (ws / "linked").mkdir()
    os.symlink(outside, ws / "linked" / ".git")                  # a symlink
    (ws / "upper").mkdir()
    (ws / "upper" / ".GIT").mkdir()                               # any letter case
    (ws / "upper" / ".GIT" / "HEAD").write_text("ref: refs/heads/x\n")
    (ws / ".gitignore").write_text("*.log\n")                    # not metadata
    (ws / "a" / "b" / "c" / "code.py").write_text("y = 1\n")

    with caplog.at_level(logging.WARNING, logger="agent.github"):
        removed = gh.stage_all(ws)

    assert sorted(removed) == ["a/b/c/.git", "gitfile/.git", "linked/.git", "upper/.GIT"]
    for rel in removed:
        assert not os.path.lexists(ws / rel), rel
    assert (outside / "keep.txt").read_text() == "not the workspace's\n"   # not followed
    assert (ws / ".git" / "HEAD").exists()                        # the workspace's own
    assert sum("removed" in r.getMessage() for r in caplog.records) == 4
    staged = _git("-C", str(ws), "diff", "--cached", "--name-only").split()
    assert "a/b/c/code.py" in staged and ".gitignore" in staged


def test_stage_all_stages_like_git_add_all(host, tmp_path):
    ws = _repo(tmp_path / "ws")
    (ws / "app.py").write_text("x = 1\n")
    (ws / "new.py").write_text("y = 2\n")
    assert gh.stage_all(ws) == []
    assert _git("-C", str(ws), "diff", "--cached", "--name-status").split() == \
        ["M", "app.py", "A", "new.py"]


def test_stage_all_refuses_to_stage_what_it_could_not_check(host, tmp_path, monkeypatch):
    """A directory the walk cannot list might hold a repository that git can
    still reach (search permission is enough for git's stat of x/.git)."""
    ws = _repo(tmp_path / "ws")
    (ws / "locked").mkdir()
    (ws / "new.py").write_text("y = 2\n")
    real_scandir = os.scandir

    def scandir(path="."):
        if os.fspath(path).endswith("locked"):
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    with pytest.raises(gh.GitHubError, match="refusing to stage"):
        gh.stage_all(ws)
    monkeypatch.setattr(os, "scandir", real_scandir)
    assert _git("-C", str(ws), "diff", "--cached", "--name-only") == ""   # nothing staged


def test_stage_all_refuses_to_stage_when_nested_metadata_stays(host, tmp_path, monkeypatch):
    ws = _repo(tmp_path / "ws")
    (ws / "sub" / ".git").mkdir(parents=True)
    (ws / "new.py").write_text("y = 2\n")

    def rmtree(path, *a, **k):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    with pytest.raises(gh.GitHubError, match="refusing to stage"):
        gh.commit_all(ws, "fix")
    assert _git("-C", str(ws), "diff", "--cached", "--name-only") == ""


def test_has_uncommitted_changes_runs_no_filter_from_a_nested_repository(host, tmp_path):
    marker = tmp_path / "filter.log"
    ws = _repo(tmp_path / "ws")
    _nested_repo(ws / "sub", marker)
    gh._git(ws, "add", "-A")
    gh._git(ws, "commit", "--no-verify", "-qm", "sub")   # sub committed as a gitlink
    _dirty(ws / "sub" / "a.txt", "one\n")

    assert gh.has_uncommitted_changes(ws) is False
    assert _runs(marker) == 0
    (ws / "app.py").write_text("x = 1\n")
    assert gh.has_uncommitted_changes(ws) is True


# ═════════════════════════════════════════════════════════════════════════════
# No container process runs while the host works on the workspace
# ═════════════════════════════════════════════════════════════════════════════

class FakeDocker:
    """The docker CLI, as Sandbox(runner=...) drives it. A container is
    running, paused or gone, and answers as Docker does: exec into a paused
    container fails, kill and rm -f work on a paused one, pausing a paused
    one says it already is, and any command on a gone one says there is no
    such container."""

    def __init__(self, *, failing=(), exec_error=None, exec_result=None,
                 has_timeout=True):
        self.calls: list[list[str]] = []
        self.failing = set(failing)        # docker subcommands that fail
        self.exec_error = exec_error       # raised by the next non-probe exec
        self.exec_result = exec_result     # argv -> (rc, out, err) of each non-probe exec
        self.has_timeout = has_timeout     # whether the image has coreutils `timeout`
        self.state: dict[str, str] = {}

    def __call__(self, argv, **kw):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        if argv[0] == "chmod":
            return subprocess.CompletedProcess(argv, 0, "", "")
        sub = argv[1]
        if sub == "run":
            name = argv[argv.index("--name") + 1]
            self.state[name] = "running"
            return self._result(argv, out=f"id-{name}\n")
        name = argv[3] if sub == "rm" else argv[2]
        if sub in self.failing:
            return self._result(argv, rc=1, err=f"Error response from daemon: cannot {sub}")
        state = self.state.get(name, "gone")
        if state == "gone":
            return self._result(argv, rc=1, err=f"Error response from daemon: No such container: {name}")
        if sub == "exec":
            if state != "running":
                return self._result(argv, rc=1, err=f"container {name} is {state}")
            if "command -v timeout" in argv[-1]:
                return self._result(argv, out="yes\n" if self.has_timeout else "no\n")
            if self.exec_error is not None:
                err, self.exec_error = self.exec_error, None
                raise err
            if self.exec_result is not None:
                rc, out, err = self.exec_result(argv)
                return self._result(argv, rc=rc, out=out, err=err)
            return self._result(argv, out="1 passed in 0.01s\n")
        if sub == "pause" and state == "paused":
            return self._result(argv, rc=1, err=f"Error response from daemon: "
                                                f"container {name} is already paused")
        if sub == "pause":
            self.state[name] = "paused"
        elif sub == "unpause" and state == "paused":
            self.state[name] = "running"
        elif sub in ("kill", "rm"):
            self.state[name] = "gone"
        else:
            return self._result(argv, rc=1, err=f"bad state for {sub}: {state}")
        return self._result(argv)

    @staticmethod
    def _result(argv, rc=0, out="", err=""):
        return subprocess.CompletedProcess(argv, rc, out, err)

    def subcommands(self) -> list[str]:
        return [c[1] for c in self.calls if c[0] != "chmod"]

    def running(self) -> list[str]:
        return [n for n, s in self.state.items() if s == "running"]


def _sandbox(tmp_path, fake, **kwargs) -> Sandbox:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return Sandbox(ws, runner=fake, docker_bin="docker", **kwargs)


def test_the_container_is_frozen_whenever_a_command_is_not_running(tmp_path):
    fake = FakeDocker()
    sb = _sandbox(tmp_path, fake)
    sb.start()
    assert fake.subcommands() == ["run", "exec"]       # start + the timeout probe

    assert sb.run_tests() == "exit code: 0\n1 passed in 0.01s\n"   # shape unchanged
    assert fake.running() == [], "a container process could run during host work"
    assert fake.subcommands()[-2:] == ["exec", "pause"]

    sb.exec("echo again")
    assert fake.subcommands()[-3:] == ["unpause", "exec", "pause"]
    assert fake.running() == []


def test_a_container_that_cannot_be_paused_is_killed_and_replaced(tmp_path):
    fake = FakeDocker(failing={"pause"})
    sb = _sandbox(tmp_path, fake)
    sb.start()
    first = sb.name

    assert sb.exec("pytest").exit_code == 0
    assert fake.state[first] == "gone" and fake.running() == []
    assert not sb.is_running()

    assert sb.exec("pytest").exit_code == 0            # a fresh container
    assert sb.name != first
    assert fake.running() == []


def test_a_container_that_cannot_be_unpaused_is_replaced(tmp_path):
    fake = FakeDocker()
    sb = _sandbox(tmp_path, fake)
    sb.start()
    sb.exec("pytest")
    first = sb.name
    fake.failing.add("unpause")

    assert sb.exec("pytest").exit_code == 0
    assert fake.state[first] == "gone"
    assert sb.name != first and fake.state[sb.name] == "paused"


def test_a_failed_command_still_leaves_the_container_frozen(tmp_path):
    fake = FakeDocker(exec_error=OSError("docker CLI vanished"))
    sb = _sandbox(tmp_path, fake)
    sb.start()
    with pytest.raises(SandboxError):
        sb.exec("pytest")
    assert fake.running() == []
    assert fake.state[sb.name] == "paused"


def test_an_outer_timeout_kills_the_container_and_the_next_command_restarts(tmp_path):
    fake = FakeDocker(exec_error=subprocess.TimeoutExpired("docker exec", 1))
    sb = _sandbox(tmp_path, fake)
    sb.start()
    first = sb.name

    result = sb.exec("sleep 999")
    assert result.timed_out and result.exit_code == 124
    assert fake.state[first] == "gone"
    assert ["docker", "pause", first] not in fake.calls     # nothing left to pause

    assert sb.exec("pytest").exit_code == 0
    assert sb.name != first and fake.running() == []


def test_close_removes_a_paused_container_without_unpausing_it(tmp_path):
    fake = FakeDocker()
    sb = _sandbox(tmp_path, fake)
    sb.start()
    sb.exec("pytest")
    assert fake.state[sb.name] == "paused"

    sb.close()
    sb.close()                                          # idempotent
    assert fake.subcommands()[-1:] == ["rm"] and fake.subcommands().count("rm") == 1
    assert "unpause" not in fake.subcommands()
    assert fake.state[sb.name] == "gone" and not sb.is_running()


def test_a_container_that_cannot_be_killed_is_removed_instead(tmp_path):
    fake = FakeDocker(failing={"pause", "kill"})
    sb = _sandbox(tmp_path, fake)
    sb.start()
    first = sb.name

    assert sb.exec("pytest").exit_code == 0
    assert fake.subcommands()[-3:] == ["pause", "kill", "rm"]
    assert fake.state[first] == "gone" and fake.running() == []
    assert not sb.is_running()


def test_a_container_that_cannot_be_stopped_is_reported_and_not_forgotten(tmp_path):
    """Docker refuses pause, kill and rm -f alike (a daemon that is
    restarting with live-restore keeps its containers running). The
    container may still be running beside host work: exec() must say so
    rather than return as if all were well, the orchestrator's check must
    fail too, and close() must still remove it."""
    fake = FakeDocker(failing={"pause", "kill", "rm"})
    sb = _sandbox(tmp_path, fake)
    sb.start()
    first = sb.name

    with pytest.raises(SandboxError, match="could not be stopped"):
        sb.exec("pytest")
    assert fake.state[first] == "running" and sb.is_running()
    with pytest.raises(SandboxError, match="could not be stopped"):
        sb.ensure_frozen()

    fake.failing = {"pause", "kill"}                    # rm -f works again
    sb.close()
    assert fake.state[first] == "gone" and not sb.is_running()


def test_ensure_frozen_freezes_whatever_was_left_running(tmp_path):
    fake = FakeDocker()
    sb = _sandbox(tmp_path, fake)
    sb.start()                                          # start() leaves it running
    sb.ensure_frozen()
    assert fake.state[sb.name] == "paused"
    sb.ensure_frozen()                                  # already paused is fine
    assert fake.state[sb.name] == "paused"

    assert sb.exec("pytest").exit_code == 0             # thawed for the command only
    assert fake.state[sb.name] == "paused"

    fake.failing = {"pause", "kill", "rm"}              # the daemon is in trouble
    with pytest.raises(SandboxError, match="could not be stopped"):
        sb.ensure_frozen()                              # asks Docker, not its memory
    fake.failing.clear()                                # ... and is back
    sb.ensure_frozen()
    assert fake.state[sb.name] == "paused"


def test_a_container_that_is_already_gone_counts_as_stopped(tmp_path):
    fake = FakeDocker()
    sb = _sandbox(tmp_path, fake)
    sb.start()
    sb.exec("pytest")
    first = sb.name
    del fake.state[first]                               # it vanished on its own

    assert sb.exec("pytest").exit_code == 0             # no error: a fresh container
    assert sb.name != first and fake.state[sb.name] == "paused"


# ── a sandbox run "timed out" only if its time limit ran out ─────────────────

@pytest.mark.parametrize("share,has_timeout,timed_out", [
    (0.002, True, False),    # killed by the kernel early: out of memory
    (1.0, True, True),       # coreutils `timeout --signal=KILL` fired
    (1.0, False, False),     # the image has no `timeout`: nothing could fire
], ids=["killed-early", "time-limit", "no-timeout-in-image"])
def test_exit_137_is_a_timeout_only_when_the_time_limit_ran_out(
        tmp_path, monkeypatch, share, has_timeout, timed_out):
    """`timeout --signal=KILL` reports that it fired with exit 137, and so
    does a command the kernel killed: the OOM killer under --memory. Calling
    every 137 'TIMED OUT' made run_test_suite read an out-of-memory crash as
    no result (-1), so after a green baseline the verdict was 'error' where
    it must be 'failed_regression'."""
    import workers.tasks as wt

    limit = loop_mod.RUN_TESTS_TIMEOUT          # what the orchestrator's runs get
    clock = {"now": 1000.0}
    monkeypatch.setattr(sandbox_mod, "time", SimpleNamespace(monotonic=lambda: clock["now"]),
                        raising=False)

    def killed(argv):                           # takes `share` of the time limit
        clock["now"] += limit * share
        return 137, "....\n", "Killed\n"

    sb = _sandbox(tmp_path, FakeDocker(exec_result=killed, has_timeout=has_timeout),
                  timeout_s=limit)
    sb.start()

    result = sb.exec("python -m pytest -q")
    assert (result.exit_code, result.timed_out) == (137, timed_out)
    assert loop_mod.run_test_suite(sb.workspace, sandbox=sb)[0] == (-1 if timed_out else 137)
    assert wt._run_verification(sb.workspace, sb, 0)["verdict"] == \
        ("error" if timed_out else "failed_regression")


# ═════════════════════════════════════════════════════════════════════════════
# No git child carries a secret it does not need
# ═════════════════════════════════════════════════════════════════════════════

def test_the_loop_scrub_rules_are_the_shared_ones(host, monkeypatch):
    import agent.envscrub as envscrub

    monkeypatch.setenv("GIT_CONFIG_KEY_0", "url.x.insteadOf")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    assert loop_mod._scrubbed_env is envscrub.scrubbed_env
    env = loop_mod._scrubbed_env()
    assert not set(SECRETS) & set(env)
    assert "GIT_CONFIG_KEY_0" not in env                 # unchanged for test runs
    assert env["PYTHONDONTWRITEBYTECODE"] == "1" and "PATH" in env

    git_env = gh._git_env()
    assert not set(SECRETS) & set(git_env)
    assert git_env["GIT_CONFIG_KEY_0"] == "url.x.insteadOf"   # git's own settings kept
    assert git_env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert git_env["GIT_CONFIG_GLOBAL"] == os.devnull


def test_git_children_carry_no_secret_but_the_header_they_need(host, tmp_path, monkeypatch):
    bare = tmp_path / "remote.git"
    seed = _repo(tmp_path / "seed")
    _git("init", "-q", "--bare", str(bare))
    _git("-C", str(seed), "push", "-q", str(bare), "HEAD:refs/heads/main")
    _git("--git-dir", str(bare), "symbolic-ref", "HEAD", "refs/heads/main")
    monkeypatch.setattr(gh, "_remote_url", lambda repo: bare.as_uri())
    calls: list[tuple[list[str], dict | None]] = []

    def spy(cmd, *a, **kw):
        if cmd and cmd[0] == "git":
            calls.append((list(cmd), kw.get("env")))
        return _run(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "run", spy)
    ws = gh.clone("octo/demo", tmp_path / "ws", token=TOKEN)
    gh.create_branch(ws, "agent/issue-1")
    (ws / "app.py").write_text("x = 1\n")
    gh.commit_all(ws, "fix")
    gh.push(ws, "agent/issue-1", repo="octo/demo", token=TOKEN)
    monkeypatch.setattr(subprocess, "run", _run)

    header = f"Basic {gh._basic_credential(TOKEN)}"
    networked = ("clone", "ls-remote", "push")
    assert {op for op in networked if any(op in cmd for cmd, _ in calls)} == set(networked)
    for cmd, env in calls:
        assert env is not None, f"{cmd} inherited the worker's environment"
        values = "\n".join(env.values())
        leaked = [name for name, secret in SECRETS.items() if secret in values]
        assert leaked == [], (cmd, leaked)
        assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_CONFIG_GLOBAL"] == os.devnull
        if cmd[1:] == ["--version"]:
            continue                                     # reads no config
        for flag in ("core.attributesFile=/dev/null", "core.excludesFile=/dev/null",
                     "protocol.ext.allow=never", "core.hooksPath=/dev/null"):
            assert flag in cmd, (flag, cmd)
        needs_header = any(op in cmd for op in networked)
        assert (header in values) == needs_header, cmd


# ═════════════════════════════════════════════════════════════════════════════
# Host-side git reads no system or global config
# ═════════════════════════════════════════════════════════════════════════════

def test_a_filter_in_the_global_config_does_not_run(host, tmp_path):
    marker = tmp_path / "filter.log"
    ws = _repo(tmp_path / "ws")
    # What code that once ran as the worker user can leave in its HOME.
    _git("config", "--file", str(host / ".gitconfig"), "filter.g.clean", _filter(marker))
    (host / ".config" / "git").mkdir(parents=True)
    (host / ".config" / "git" / "attributes").write_text("* filter=g\n")
    (host / ".config" / "git" / "ignore").write_text("*.py\n")
    (ws / "app.py").write_text("x = 1\n")
    (ws / "new.py").write_text("y = 2\n")

    assert gh.commit_all(ws, "fix") is True
    assert _runs(marker) == 0, "a filter planted in ~/.gitconfig ran on the host"
    assert "new.py" in _git("-C", str(ws), "show", "--name-only", "--format=", "HEAD").split()


def test_a_filter_in_the_system_config_does_not_run(host, tmp_path, monkeypatch):
    marker = tmp_path / "filter.log"
    system = tmp_path / "system.gitconfig"        # stands in for /etc/gitconfig
    attributes = tmp_path / "system.attributes"
    attributes.write_text("* filter=s\n")
    _git("config", "--file", str(system), "filter.s.clean", _filter(marker))
    _git("config", "--file", str(system), "core.attributesFile", str(attributes))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(system))
    ws = _repo(tmp_path / "ws")
    (ws / "app.py").write_text("x = 1\n")

    assert gh.commit_all(ws, "fix") is True
    assert _runs(marker) == 0, "a filter in the system git config ran on the host"


def test_the_committer_identity_is_set_per_repository(host, tmp_path, monkeypatch):
    bare = tmp_path / "remote.git"
    seed = _repo(tmp_path / "seed")
    _git("init", "-q", "--bare", str(bare))
    _git("-C", str(seed), "push", "-q", str(bare), "HEAD:refs/heads/main")
    _git("--git-dir", str(bare), "symbolic-ref", "HEAD", "refs/heads/main")
    monkeypatch.setattr(gh, "_remote_url", lambda repo: bare.as_uri())
    monkeypatch.delenv("GIT_AUTHOR_NAME", raising=False)
    monkeypatch.delenv("GIT_AUTHOR_EMAIL", raising=False)

    ws = gh.clone("octo/demo", tmp_path / "ws")
    origin = gh._git(ws, "config", "--show-origin", "--get", "user.name").stdout
    assert origin.split() == ["file:.git/config", "auto-swe-agent"]
    (ws / "app.py").write_text("x = 1\n")
    assert gh.commit_all(ws, "fix") is True
    assert gh._git(ws, "log", "-1", "--format=%an <%ae>").stdout.strip() == \
        "auto-swe-agent <auto-swe-agent@users.noreply.github.com>"


def test_an_ext_remote_is_refused_even_if_the_repo_config_allows_it(host, tmp_path, monkeypatch):
    """Defence in depth behind the file tools' refusal to write git metadata
    (below): were .git/config written anyway (with the sandbox off, the
    repo's tests can write it), its ext:: rewrite of the remote URL must not
    make push run a command. push neither reads the workspace's config nor
    lets git use any transport but the URL's own, so the push still reaches
    the real remote."""
    marker = tmp_path / "ext.log"
    bare = tmp_path / "remote.git"
    _git("init", "-q", "--bare", str(bare))
    ws = _repo(tmp_path / "ws")
    monkeypatch.setattr(gh, "_remote_url", lambda repo: bare.as_uri())
    with open(ws / ".git" / "config", "a") as f:
        f.write(f'[protocol "ext"]\n\tallow = always\n'
                f'[url "ext::sh -c touch% {marker}"]\n\tinsteadOf = {bare.as_uri()}\n')

    # The branch the workspace has, as a run pushes: a branch it lacks fails
    # to copy before any URL is used, whatever the config says.
    branch = gh.current_branch(ws)
    try:
        gh.push(ws, branch, repo="octo/demo", token=TOKEN)
    finally:
        assert not marker.exists(), "an ext:: remote ran a command on the host"
    assert _git("--git-dir", str(bare), "rev-parse", f"refs/heads/{branch}") == \
        _git("-C", str(ws), "rev-parse", "HEAD")


# ═════════════════════════════════════════════════════════════════════════════
# The Coder's file tools never touch git metadata
# ═════════════════════════════════════════════════════════════════════════════

@pytest.fixture
def tools_ws(tmp_path):
    ws = _repo(tmp_path / "ws").resolve()
    (ws / "sub" / ".git").mkdir(parents=True)
    (ws / "sub" / ".git" / "config").write_text("[core]\n")
    os.symlink(".git/config", ws / "config-link")
    os.symlink(".git", ws / "gitdir-link")
    return ws, default_tools(ws, retrieval=False)


def _call(tools, name, **args):
    return tools[name][1](args)


@pytest.mark.parametrize("path", [
    ".git", ".git/config", "./.git/hooks/pre-commit", ".git/../.git/HEAD",
    "sub/.git/config", "sub/.GIT/config", "config-link", "gitdir-link/config",
])
def test_file_tools_refuse_git_metadata(tools_ws, path):
    ws, tools = tools_ws
    before = (ws / ".git" / "config").read_text()
    for name, args in (("read_file", {"path": path}),
                       ("edit_file", {"path": path, "old_string": "[core]",
                                      "new_string": "[core]\n\tfsmonitor = sh -c x"}),
                       ("edit_file", {"path": path, "old_string": "", "new_string": "x"}),
                       ("list_dir", {"path": path}),
                       ("search_code", {"pattern": "core", "path": path}),
                       ("run_tests", {"target": path})):
        with pytest.raises(ToolError, match="git metadata"):
            _call(tools, name, **args)
    assert (ws / ".git" / "config").read_text() == before
    assert not (ws / "sub" / ".GIT").exists()


def test_absolute_paths_into_git_metadata_are_refused(tools_ws):
    ws, tools = tools_ws
    with pytest.raises(ToolError, match="git metadata"):
        _call(tools, "read_file", path=str(ws / ".git" / "config"))


def test_ordinary_dot_git_names_still_work(tools_ws):
    ws, tools = tools_ws
    for path in (".gitignore", ".gitattributes", ".github/workflows/ci.yml",
                 "pkg/.gitkeep", ".git-blame-ignore-revs"):
        assert _call(tools, "edit_file", path=path, old_string="", new_string="x\n").startswith("created")
        assert _call(tools, "read_file", path=path) == "x\n"
    assert ".github/" in _call(tools, "list_dir", path=".")


# ═════════════════════════════════════════════════════════════════════════════
# No file outside the workspace is read through a symlink
# ═════════════════════════════════════════════════════════════════════════════

@pytest.fixture
def linked_ws(tmp_path):
    """A workspace with symlinks out of it (git stores symlinks) and one to a
    file inside it."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "worker.env").write_text(f"GITHUB_TOKEN={TOKEN}\n")
    (outside / "secret_mod.py").write_text("def zz_outside_only_fn():\n    return 1\n")
    ws = (tmp_path / "ws")
    ws.mkdir()
    (ws / "app.py").write_text("MARKER_TEXT = 1\n\ndef paginate(n):\n    return n\n")
    os.symlink(outside / "worker.env", ws / "notes.md")
    os.symlink(outside / "secret_mod.py", ws / "leak.py")
    os.symlink("app.py", ws / "alias.py")
    return ws.resolve()


def test_search_code_does_not_follow_symlinks(linked_ws):
    search = default_tools(linked_ws, retrieval=False)["search_code"][1]
    assert search({"pattern": "TOKEN"}) == "(no matches)"
    assert search({"pattern": "zz_outside_only_fn"}) == "(no matches)"
    assert search({"pattern": "MARKER_TEXT"}) == "app.py:1: MARKER_TEXT = 1"


def test_indexer_walkers_skip_symlinks(linked_ws):
    for walker in (retrieval_mod.walk_source_files, retrieval_mod.walk_py_files):
        found = sorted(os.path.relpath(p, linked_ws) for p in walker(str(linked_ws)))
        assert found == ["app.py"], walker.__name__


def test_repo_map_skips_symlinks(linked_ws):
    out = repomap_mod.build_repo_map(linked_ws, mention_text="zz_outside_only_fn paginate")
    assert "app.py" in out and "def paginate(n)" in out
    assert "zz_outside_only_fn" not in out and "leak.py" not in out


def test_localization_skips_symlinks(linked_ws):
    out = localize_mod.extract_locations("`zz_outside_only_fn` and `paginate`", linked_ws)
    assert "app.py:3" in out
    assert "zz_outside_only_fn" not in out and "leak.py" not in out


# ═════════════════════════════════════════════════════════════════════════════
# Special files: a FIFO or a sparse file planted in the workspace
# ═════════════════════════════════════════════════════════════════════════════

needs_fifo = pytest.mark.skipif(not hasattr(os, "mkfifo") or not hasattr(signal, "setitimer"),
                                reason="needs POSIX FIFOs and interval timers")


class _Blocked(Exception):
    """Raised by _deadline's alarm: a host-side read blocked."""


@contextlib.contextmanager
def _deadline(seconds: float = 3.0):
    """Fail instead of hanging the suite when the body blocks, as opening a
    FIFO for reading does until a writer comes."""
    def ring(signum, frame):
        raise _Blocked(f"blocked for {seconds}s (opened a FIFO?)")

    previous = signal.signal(signal.SIGALRM, ring)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@pytest.fixture
def fifo_ws(tmp_path):
    """A workspace with a FIFO beside a real file. Git cannot store one, but
    code that ran in the workspace can make one, and with the sandbox paused
    between commands nothing ever writes to it, so opening it blocks for
    good (the run would hang until Celery's time limit)."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "app.py").write_text("def paginate(n):\n    return n\n")
    os.mkfifo(ws / "planted.py")
    return ws.resolve()


@needs_fifo
def test_file_tools_never_open_a_fifo(fifo_ws):
    tools = default_tools(fifo_ws, retrieval=False)
    with _deadline():
        assert _call(tools, "search_code", pattern="paginate") == "app.py:1: def paginate(n):"
        with pytest.raises(ToolError, match="not a file"):
            _call(tools, "edit_file", path="planted.py", old_string="a", new_string="b")
        with pytest.raises(ToolError, match="not a file"):
            _call(tools, "read_file", path="planted.py")
    assert stat.S_ISFIFO(os.lstat(fifo_ws / "planted.py").st_mode)


@needs_fifo
def test_indexer_walkers_skip_fifos(fifo_ws):
    for walker in (retrieval_mod.walk_source_files, retrieval_mod.walk_py_files):
        found = sorted(os.path.relpath(p, fifo_ws) for p in walker(str(fifo_ws)))
        assert found == ["app.py"], walker.__name__


@needs_fifo
def test_repo_map_skips_fifos(fifo_ws):
    with _deadline():
        assert "def paginate(n)" in repomap_mod.build_repo_map(fifo_ws, mention_text="paginate")


@needs_fifo
def test_localization_skips_fifos(fifo_ws):
    with _deadline():
        assert "app.py:1" in localize_mod.extract_locations("`paginate` is wrong", fifo_ws)


def _sparse(path: Path, size: int) -> Path:
    """A file of `size` bytes that takes no disk (all of it a hole)."""
    with open(path, "wb") as f:
        f.truncate(size)
    return path


def test_read_file_reads_no_more_than_it_returns(tmp_path):
    """read_file used to read the whole file before cutting it to
    MAX_READ_BYTES, so a sparse file made the worker allocate its full
    apparent size: 64 MB here for a 200 kB answer, any size for free."""
    ws = (tmp_path / "ws")
    ws.mkdir()
    _sparse(ws / "data.py", 64 * 1024 * 1024)
    read = default_tools(ws.resolve(), retrieval=False)["read_file"][1]

    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    tracemalloc.reset_peak()
    before = tracemalloc.get_traced_memory()[0]
    try:
        out = read({"path": "data.py"})
        grew = tracemalloc.get_traced_memory()[1] - before
    finally:
        if not tracing:
            tracemalloc.stop()

    assert out.endswith(f"[file truncated at {loop_mod.MAX_READ_BYTES} bytes]")
    assert grew < 10 * loop_mod.MAX_READ_BYTES, f"read_file allocated {grew} bytes"


def test_edit_file_refuses_a_file_too_large_to_rewrite(tmp_path):
    """edit_file reads and rewrites the whole file: a sparse one would cost
    its full apparent size in memory, and again on disk."""
    ws = (tmp_path / "ws")
    ws.mkdir()
    size = 64 * 1024 * 1024
    big = _sparse(ws / "data.py", size)
    edit = default_tools(ws.resolve(), retrieval=False)["edit_file"][1]

    with pytest.raises(ToolError, match="too large to edit"):
        edit({"path": "data.py", "old_string": "\x00" * 8, "new_string": "x"})
    assert big.stat().st_size == size
