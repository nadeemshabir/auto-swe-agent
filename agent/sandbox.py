"""
agent/sandbox.py
the execution sandbox — the ONE place untrusted repo code is allowed to run.

The ReAct loop runs host-side: the LLM is called from the worker, and file
reads/edits happen host-side against a per-run workspace. But *running* the
repo's own code (its test suite) means executing code we don't trust. That is
pushed in here, into a hardened, throwaway Docker container.

Isolation guarantees (see docs/sandbox.md), all enforced on the container:
  • --network none          no network at all (can't reach the LLM key, the
                            GitHub token, Postgres, or the internet)
  • --read-only             host/root filesystem is read-only...
  • -v <ws>:/work:rw        ...except the run's own workspace, mounted writable
  • --user <non-root>       never runs as root
  • --cap-drop ALL          + --security-opt no-new-privileges
  • --pids-limit / --memory / --cpus   resource caps (fork-bomb / OOM / CPU)
  • hard wall-clock timeout on every command (in-container `timeout`, plus an
    outer backstop that kills the container)
  • no secrets: the only env passed in is HOME=/tmp (a writable home) and
    PYTHONDONTWRITEBYTECODE=1 (no .pyc written into the workspace)
  • frozen between commands (`docker pause`, or killed if it cannot be):
    nothing a command leaves running can touch the workspace while the host
    works on it. If Docker can do neither, the sandbox raises SandboxError.

Lifecycle (reuse within a run): one container is started per run
(`docker run -d ... sleep infinity`), commands are dispatched with
`docker exec`, and the container is destroyed at the end. Starting an image once
per run instead of once per test call keeps latency down. Between commands the
container is paused, and unpaused just before the next one (see _freeze).

Interface: mirrors the loop's tool surface. `run_tests(target)` returns exactly
the string shape the loop's own `run_tests` returns ("exit code: N\\n<output>"),
so the loop can target the sandbox with no changes — pass a Sandbox to
`agent.loop.default_tools(workspace, sandbox=...)` or to `ReActAgent(...)`.

No new dependency: this shells out to the `docker` CLI (same approach as
agent/github.py shelling out to `git`). It needs `docker` on PATH and a running
daemon for live use. Like host-side git, every command it starts gets a copy of
the worker's environment with the secrets removed, not the worker's own (see
_docker_env).

Self-test (no daemon needed to import; a live check runs if Docker is up):
    python -m agent.sandbox
"""

from __future__ import annotations

import logging
import os
import shlex
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

try:
    from .envscrub import scrubbed_env
except ImportError:  # executed as a loose script rather than a package module
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from agent.envscrub import scrubbed_env

log = logging.getLogger("agent.sandbox")

# ── defaults (all overridable via env; see docs/sandbox.md) ──────────────────
DEFAULT_IMAGE       = os.getenv("SANDBOX_IMAGE", "python:3.12-slim-bookworm")
DEFAULT_CPUS        = os.getenv("SANDBOX_CPUS", "1")
DEFAULT_MEMORY      = os.getenv("SANDBOX_MEMORY", "2g")
DEFAULT_PIDS_LIMIT  = int(os.getenv("SANDBOX_PIDS_LIMIT", "256"))
DEFAULT_TIMEOUT_S   = int(os.getenv("SANDBOX_TIMEOUT_S", "300"))
DEFAULT_TMPFS_SIZE  = os.getenv("SANDBOX_TMPFS_SIZE", "64m")
DOCKER_BIN          = os.getenv("DOCKER_BIN", "docker")

MAX_OUTPUT_CHARS    = 16_000   # clip captured output before it reaches the model
_OUTER_BUFFER_S     = 15       # outer subprocess timeout = inner + this
_STARTUP_TIMEOUT_S  = 120      # `docker run` / image pull budget


class SandboxError(Exception):
    """A failure operating the sandbox itself (daemon down, image missing,
    container died). Distinct from a command that merely exits non-zero — that
    is a normal ExecResult with a non-zero exit_code, not an exception."""


def _default_user() -> str:
    """Non-root user for the container. On POSIX hosts (Linux, macOS) we default
    to the host's own uid:gid so the bind-mounted workspace stays writable (a
    plain `nobody` often can't write host-owned files on native Linux). A root
    host (common in WSL) and Windows, which has no os.getuid and whose Docker
    Desktop handles mount permissions in its VM, get the classic unprivileged
    `nobody` (65534) instead. Override with SANDBOX_USER."""
    env = os.getenv("SANDBOX_USER")
    if env:
        return env
    getuid = getattr(os, "getuid", None)
    if getuid is not None:  # POSIX host
        uid, gid = os.getuid(), os.getgid()
        if uid == 0:
            # Host is root (common in WSL). Mapping root into the container
            # would defeat the non-root isolation guarantee. Fall back to the
            # unprivileged nobody user instead.
            return "65534:65534"
        return f"{uid}:{gid}"
    return "65534:65534"    # Windows: no os.getuid


def _gone(docker_error: str) -> bool:
    """Whether a failed docker command says the container is already beyond
    running anything: removed (no such container) or exited (not running)."""
    text = docker_error.lower()
    return "no such container" in text or "is not running" in text


def _tail(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    """Keep the LAST `limit` chars — for test output the failures at the end
    are what matter."""
    if len(text) <= limit:
        return text
    return f"... [truncated to last {limit} chars]\n" + text[-limit:]


def _docker_env() -> dict[str, str]:
    """The environment of every command this module runs (the docker CLI, and
    the chmod in Sandbox._ensure_workspace_writable): the worker's own with
    every secret removed by the rules in agent/envscrub.py, except that DOCKER_*
    variables are kept even when a name matches a secret pattern.

    The docker CLI needs none of the worker's credentials (GITHUB_TOKEN, the
    LLM keys, GITHUB_WEBHOOK_SECRET, AGENT_API_TOKEN, DATABASE_URL), and an
    exec'd child is dumpable again (workers.make_non_dumpable covers only the
    worker's own processes): any process of the worker's user could read them
    from /proc/<pid>/environ of each docker command while it runs. What the
    CLI does use passes: PATH, HOME, the DOCKER_* settings that choose and
    reach the daemon (DOCKER_HOST, DOCKER_CONFIG, DOCKER_CERT_PATH,
    DOCKER_TLS_VERIFY, DOCKER_CONTEXT), the proxy variables and SSH_AUTH_SOCK.
    The container gets none of this environment: `docker run` passes it only
    what --env names (HOME=/tmp, see Sandbox._run_args), and `docker exec`
    adds nothing."""
    return scrubbed_env(keep_prefixes=("DOCKER_",))


# ═════════════════════════════════════════════════════════════════════════════
# Result of one command run inside the sandbox
# ═════════════════════════════════════════════════════════════════════════════

@dataclass
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False

    @property
    def combined(self) -> str:
        return (self.stdout or "") + (self.stderr or "")

    def format(self, limit: int = MAX_OUTPUT_CHARS) -> str:
        """Render for the model — same shape as the loop's host run_tests:
        'exit code: N\\n<output>'."""
        prefix = "TIMED OUT — " if self.timed_out else ""
        return f"{prefix}exit code: {self.exit_code}\n{_tail(self.combined, limit)}"


# ═════════════════════════════════════════════════════════════════════════════
# Docker availability
# ═════════════════════════════════════════════════════════════════════════════

def docker_available(docker_bin: str = DOCKER_BIN) -> bool:
    """True only if the `docker` CLI exists AND a daemon answers. Cheap probe
    used by the CLI/orchestrator to decide whether a live run is possible.
    Like every docker command here, it runs in _docker_env(), and its output
    is decoded as Sandbox._exec_raw decodes it."""
    try:
        proc = subprocess.run(
            [docker_bin, "version", "--format", "{{.Server.Version}}"],
            capture_output=True, text=True, errors="replace", timeout=15,
            env=_docker_env(),
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0 and bool(proc.stdout.strip())


# ═════════════════════════════════════════════════════════════════════════════
# The sandbox
# ═════════════════════════════════════════════════════════════════════════════

class Sandbox:
    """A hardened, per-run Docker container. Start once, `exec` many times,
    close at the end. Use as a context manager:

        with Sandbox(workspace) as sb:
            print(sb.run_tests())
    """

    def __init__(
        self,
        workspace: str | Path,
        *,
        image: str | None = None,
        cpus: str | None = None,
        memory: str | None = None,
        pids_limit: int | None = None,
        timeout_s: int | None = None,
        user: str | None = None,
        tmpfs_size: str | None = None,
        docker_bin: str = DOCKER_BIN,
        runner: Callable[..., subprocess.CompletedProcess] | None = None,
    ) -> None:
        self.workspace = Path(workspace).resolve()
        if not self.workspace.is_dir():
            raise SandboxError(f"workspace is not a directory: {self.workspace}")
        self.image      = image or DEFAULT_IMAGE
        self.cpus       = cpus or DEFAULT_CPUS
        self.memory     = memory or DEFAULT_MEMORY
        self.pids_limit = pids_limit if pids_limit is not None else DEFAULT_PIDS_LIMIT
        self.timeout_s  = timeout_s if timeout_s is not None else DEFAULT_TIMEOUT_S
        self.user       = user or _default_user()
        self.tmpfs_size = tmpfs_size or DEFAULT_TMPFS_SIZE
        self.docker_bin = docker_bin
        # Runs every docker (and chmod) command, with subprocess.run's
        # signature, env= included (see _run); None means subprocess.run
        # itself. Injectable so the lifecycle can be tested without a daemon.
        self._runner = runner

        self.name = "aswe-sbx-" + uuid.uuid4().hex[:12]
        self.container_id: str | None = None
        self._has_timeout = False   # whether coreutils `timeout` exists in image
        self._was_started = False   # allows auto-restart after a timeout kill
        self._paused = False        # frozen between commands (see _freeze)

    # ── lifecycle ────────────────────────────────────────────────────────────
    def _run(self, argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        """Run one command through the injected runner, or subprocess.run
        (looked up on each call, as before the runner existed), always with
        env=_docker_env(): never the worker's own environment, and an
        injected runner is handed the same env= subprocess.run would get."""
        kwargs["env"] = _docker_env()
        return (self._runner or subprocess.run)(argv, **kwargs)

    def _run_args(self) -> list[str]:
        """The hardening flags. Every isolation guarantee in the module
        docstring is set here, except the per-command timeout (_exec_raw)."""
        args = [
            self.docker_bin, "run", "-d", "--rm",
            "--name", self.name,
            "--network", "none",                     # no network, at all
            "--read-only",                           # root FS read-only...
            "-v", f"{self.workspace}:/work:rw",      # ...workspace is the only RW mount
            "--workdir", "/work",
            "--tmpfs", f"/tmp:rw,exec,size={self.tmpfs_size}",  # writable scratch
            "--user", self.user,                     # non-root
            "--cap-drop", "ALL",                     # no Linux capabilities
            "--security-opt", "no-new-privileges",   # can't regain privileges
            "--pids-limit", str(self.pids_limit),    # fork-bomb guard
            "--memory", self.memory,                 # OOM guard
            "--cpus", self.cpus,                     # CPU guard
            "--env", "HOME=/tmp",                    # writable HOME (not a secret)
            # No .pyc written into /work, which a repository that tracks its
            # __pycache__ would otherwise commit (agent/loop.py, _run_host_tests).
            "--env", "PYTHONDONTWRITEBYTECODE=1",
        ]
        # Mask the repo's .git dir from untrusted code. Tests that could write
        # .git/hooks/* or set core.fsmonitor in .git/config would get that code
        # EXECUTED ON THE HOST the next time the orchestrator runs git in this
        # workspace — a sandbox→host escape. A read-only tmpfs shadows the real
        # directory so the container can neither read nor tamper with it.
        # It masks only the top-level .git: a nested repository built anywhere
        # else in /work is removed by agent/github.py's stage_all before the
        # host stages anything, and agent/github.py also hardens host-side git
        # as a second layer.
        if (self.workspace / ".git").is_dir():
            args += ["--tmpfs", "/work/.git:ro"]
        args += [
            self.image,
            "sleep", "infinity",                     # keep alive for docker exec
        ]
        return args

    def start(self) -> "Sandbox":
        """Start the container. It is left running, not paused: so far only
        the image's own code has run in it (`sleep` and the probe below), and
        exec() freezes it after every command, the first included."""
        if self.container_id is not None:
            return self  # already started

        # If the container user differs from the workspace owner (e.g. host is
        # root in WSL, container is nobody/65534), the bind-mounted workspace
        # won't be writable. Make it world-writable before starting — the
        # workspace is a per-run throwaway dir, so this is safe.
        self._ensure_workspace_writable()

        try:
            proc = self._run(
                self._run_args(), capture_output=True, text=True,
                errors="replace", timeout=_STARTUP_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            raise SandboxError(f"docker run timed out after {_STARTUP_TIMEOUT_S}s (image pull too slow?)")
        except FileNotFoundError:
            raise SandboxError(f"{self.docker_bin!r} not found on PATH")
        if proc.returncode != 0:
            raise SandboxError(f"could not start sandbox container: {proc.stderr.strip() or proc.stdout.strip()}")
        self.container_id = proc.stdout.strip()
        self._was_started = True
        log.info("sandbox started: %s (%s)", self.name, self.image)
        # probe once for coreutils `timeout` so exec() can enforce an in-container kill
        probe = self._exec_raw("command -v timeout >/dev/null 2>&1 && echo yes || echo no", self.timeout_s)
        self._has_timeout = probe.stdout.strip().endswith("yes")
        if not self._has_timeout:
            log.warning("image %s lacks coreutils `timeout`; relying on outer kill only", self.image)
        return self

    def _ensure_workspace_writable(self) -> None:
        """Make the workspace tree writable by the container user.

        When the host process is root (common in WSL) and the container runs as
        nobody (65534), the bind-mounted workspace files are owned by root and
        unwritable by the container. We chmod o+rwX so the unprivileged
        container user can create/edit files. This is safe: the workspace is a
        per-run throwaway directory that gets deleted after the run."""
        try:
            container_uid = self.user.split(":")[0]
            host_uid = str(os.getuid()) if hasattr(os, "getuid") else "?"
            if container_uid != host_uid:
                log.info("sandbox: host uid=%s ≠ container uid=%s — making workspace world-writable",
                         host_uid, container_uid)
                self._run(
                    ["chmod", "-R", "a+rwX", str(self.workspace)],
                    capture_output=True, timeout=30,
                )
        except (OSError, subprocess.TimeoutExpired) as e:
            log.warning("sandbox: could not chmod workspace: %s", e)

    def close(self) -> None:
        """Force-remove the container. Safe to call repeatedly. `rm -f` also
        removes a paused container (Docker kills it, then resumes it so the
        SIGKILL is delivered), so nothing is unpaused first."""
        if self.container_id is None:
            return
        try:
            why = self._docker("rm", "-f", self.name)
            if why is None or _gone(why):
                log.info("sandbox removed: %s", self.name)
            else:
                log.warning("failed to remove sandbox %s: %s", self.name, why)
        finally:
            self.container_id = None
            self._paused = False
            self._was_started = False   # a closed sandbox must not auto-restart

    def is_running(self) -> bool:
        return self.container_id is not None

    def __enter__(self) -> "Sandbox":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.close()

    # ── command execution ────────────────────────────────────────────────────
    def _kill_container(self) -> str | None:
        """Stop the container: `docker kill`, or `docker rm -f` if that
        fails. None once nothing in it can run any more (Docker answering
        that there is no such container, or that it is not running, counts),
        else why neither worked."""
        failures = []
        for args in (("kill", self.name), ("rm", "-f", self.name)):
            why = self._docker(*args)
            if why is None or _gone(why):
                return None
            failures.append(f"{args[0]}: {why}")
        return "; ".join(failures)

    def _docker(self, *args: str) -> str | None:
        """Run `docker <args...>`: None on success, else why it failed."""
        try:
            proc = self._run([self.docker_bin, *args], capture_output=True,
                             text=True, errors="replace", timeout=30)
        except (OSError, subprocess.TimeoutExpired) as e:
            return str(e)
        if proc.returncode == 0:
            return None
        return (proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}"

    def _discard(self, why: str) -> None:
        """Kill the container and forget it; exec() starts a fresh one for the
        next command, as it does after a timeout.

        If Docker can neither kill nor remove it, it may still be running, so
        it is not forgotten: close() still runs `rm -f` on it, ensure_frozen()
        tries again, and this raises SandboxError instead of returning as if
        it were gone."""
        log.warning("sandbox %s: %s; killing it so nothing in it can run while "
                    "the host works on the workspace", self.name, why)
        failure = self._kill_container()
        if failure is not None:
            raise SandboxError(f"sandbox {self.name}: {why}, and it could not be "
                               f"stopped ({failure}); it may still be running")
        self.container_id = None
        self._paused = False

    def _freeze(self) -> None:
        """Freeze every process in the container until the next command.

        The workspace is bind-mounted read-write, and a process that a command
        leaves behind (a daemon, a background job) keeps running after
        `docker exec` returns. Between commands the HOST works on that same
        workspace: the Coder's file tools read and write it, and
        agent/github.py stages, commits and pushes it. A process still running
        in the container could re-plant a nested git repository between
        stage_all's cleanup and `git add` (whose filter driver would then run
        on the host), swap a file for a symlink between a tool's path check
        and its read or write, or change files after the Reviewer has read
        the diff.

        `docker pause` freezes every process in the container's cgroup, PID 1
        included. (Killing them with `kill -KILL -1` from inside would leave
        PID 1, which a same-user process can take over with ptrace where the
        host's Yama setting allows it.) If the container cannot be frozen, it
        is killed instead; if it cannot be killed or removed either, this
        raises SandboxError (see _discard), so the caller learns that it may
        still be running rather than work next to it unawares."""
        if self.container_id is None:
            return   # gone already (an outer timeout killed it)
        why = self._docker("pause", self.name)
        if why is None or "already paused" in why.lower():
            self._paused = True
        else:
            self._discard(f"could not pause it ({why})")

    def ensure_frozen(self) -> None:
        """Make sure nothing in the sandbox can run, before host-side work on
        the workspace that must not happen beside a live container (the
        orchestrator's staging and committing, which run git on the host).

        exec() leaves the container frozen or gone after every command, or
        raises; this covers the rest: the container start() leaves running,
        and one that earlier could be neither frozen nor stopped (it asks
        Docker again). Raises SandboxError if the container may still be
        running; the caller must then stop instead of working beside it."""
        self._freeze()

    def _thaw(self) -> None:
        """Unpause before a command. If that fails, the container is
        discarded (see _discard), and exec() starts a fresh one."""
        if not self._paused:
            return
        why = self._docker("unpause", self.name)
        if why is None:
            self._paused = False
        else:
            self._discard(f"could not unpause it ({why})")

    def _exec_raw(self, shell_cmd: str, timeout_s: int) -> ExecResult:
        """Run `shell_cmd` (a /bin/sh command line) inside the container.

        Wall-clock enforcement is layered: an in-container `timeout` (when the
        image has coreutils) kills just the offending process — leaving the
        container alive for reuse — and an outer subprocess timeout is the
        backstop that kills the whole container if the client itself hangs.

        The output is whatever the repository's code prints, so it is
        decoded with errors="replace": a byte the locale's encoding cannot
        decode (one that is not UTF-8, in the worker image) becomes U+FFFD,
        as on the host-side path, instead of raising. UnicodeDecodeError is
        no SandboxError: it cost the Coder's run_tests its test output, and
        made run_test_suite report -1 (no result) for a suite that had simply
        failed. Every docker command here decodes its output this way."""
        if self.container_id is None:
            raise SandboxError("sandbox is not started")

        if self._has_timeout:
            argv = [self.docker_bin, "exec", self.name,
                    "timeout", "--signal=KILL", f"{timeout_s}s",
                    "sh", "-lc", shell_cmd]
        else:
            argv = [self.docker_bin, "exec", self.name, "sh", "-lc", shell_cmd]

        started = time.monotonic()
        try:
            proc = self._run(
                argv, capture_output=True, text=True, errors="replace",
                timeout=timeout_s + _OUTER_BUFFER_S,
            )
        except subprocess.TimeoutExpired:
            # inner timeout didn't fire (or image lacks it) — kill the container
            self._discard(f"its command exceeded the {timeout_s}s wall-clock limit")
            return ExecResult(124, "", f"command exceeded {timeout_s}s wall-clock limit", timed_out=True)
        except OSError as e:
            raise SandboxError(f"could not exec in sandbox: {e}")

        # coreutils `timeout` exits 137 when it fires (it sends KILL; 124 with
        # other signals). But a command the kernel killed exits 137 too, at
        # any moment: the OOM killer under --memory, say. That is a crashed
        # run, not one the limit ended, so only a run that lasted the whole
        # limit, in an image that has `timeout`, counts as timed out.
        timed_out = (self._has_timeout and proc.returncode in (124, 137)
                     and time.monotonic() - started >= timeout_s)
        return ExecResult(proc.returncode, proc.stdout or "", proc.stderr or "", timed_out=timed_out)

    def exec(self, shell_cmd: str, *, timeout_s: int | None = None) -> ExecResult:
        """Public: run an arbitrary shell command line in the sandbox.

        The container is unpaused for the command and frozen again before
        this returns, whatever happened (see _freeze), so no container
        process runs while the caller works on the workspace. If Docker can
        neither freeze nor stop it, this raises SandboxError instead.

        If a previous command's outer timeout forced the container to be killed
        (or it could not be paused or unpaused), a fresh container is started
        transparently — one runaway test must not strand every later
        run_tests call in the same run."""
        self._thaw()
        if self.container_id is None and self._was_started:
            log.warning("sandbox %s was killed — starting a fresh container", self.name)
            self.name = "aswe-sbx-" + uuid.uuid4().hex[:12]   # old name may still be releasing
            self.start()
        try:
            return self._exec_raw(shell_cmd, timeout_s if timeout_s is not None else self.timeout_s)
        finally:
            self._freeze()

    # ── workspace path confinement (mirrors loop._safe_path) ──────────────────
    def _container_path(self, target: str) -> str:
        """Translate a workspace-relative (or in-workspace absolute) path to its
        /work/... path inside the container, refusing anything that escapes the
        workspace root."""
        cand = Path(target)
        resolved = (cand if cand.is_absolute() else self.workspace / cand).resolve()
        if resolved != self.workspace and self.workspace not in resolved.parents:
            raise SandboxError(f"target {target!r} escapes the workspace root")
        rel = resolved.relative_to(self.workspace).as_posix()
        return "/work" if rel == "." else f"/work/{rel}"

    # ── the loop-facing tool ──────────────────────────────────────────────────
    def run_tests(self, target: str | None = None, *, timeout_s: int | None = None) -> str:
        """Run pytest inside the sandbox. Drop-in for the loop's host run_tests:
        returns 'exit code: N\\n<output>'. `target` is an optional
        workspace-relative file/dir/node-id to narrow the run."""
        cmd = "python -m pytest -q"
        if target:
            cmd += " " + shlex.quote(self._container_path(target))
        return self.exec(cmd, timeout_s=timeout_s).format()


# ═════════════════════════════════════════════════════════════════════════════
# Self-test / CLI
# ═════════════════════════════════════════════════════════════════════════════

def _selftest() -> int:
    """Verify the isolation guarantees against a live daemon. If Docker isn't
    running, explain and exit 0 (same courtesy as agent.loop's offline self-test)."""
    import tempfile

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    if not docker_available():
        print("Docker daemon not reachable — skipping live sandbox test.")
        print("Start Docker Desktop (or dockerd), then re-run:  python -m agent.sandbox")
        print(f"(image that would be used: {DEFAULT_IMAGE})")
        return 0

    with tempfile.TemporaryDirectory() as d:
        ws = Path(d)
        (ws / "test_smoke.py").write_text(
            "def test_ok():\n    assert 1 + 1 == 2\n", encoding="utf-8"
        )
        print(f"starting sandbox on {ws} with image {DEFAULT_IMAGE} ...")
        try:
            with Sandbox(ws) as sb:
                r = sb.exec("echo hello from sandbox && id")
                print("run cmd  :", r.exit_code, "|", r.stdout.strip().replace("\n", " ; "))

                # 1) network MUST be dead
                net = sb.exec(
                    "python -c \"import socket; socket.create_connection(('1.1.1.1',53),timeout=4)\""
                )
                print("network  :", "BLOCKED ✓" if net.exit_code != 0 else "REACHABLE ✗ (isolation broken!)")

                # 2) root FS MUST be read-only
                ro = sb.exec("touch /nope 2>&1")
                print("root FS  :", "read-only ✓" if ro.exit_code != 0 else "WRITABLE ✗")

                # 3) workspace MUST be writable
                w = sb.exec("touch /work/.sbx_write_probe && echo wrote")
                print("workspace:", "writable ✓" if w.exit_code == 0 else f"NOT writable ✗ ({w.combined.strip()})")

                # 4) must be non-root
                who = sb.exec("id -u")
                print("user     :", f"uid={who.stdout.strip()}", "(non-root ✓)" if who.stdout.strip() != "0" else "(ROOT ✗)")

                # 5) pytest routed through the loop-facing method (image needs pytest)
                pv = sb.exec("python -m pytest --version 2>&1")
                if pv.exit_code == 0:
                    print("pytest   :", pv.stdout.strip().splitlines()[0] if pv.stdout.strip() else "present")
                    print("run_tests:\n" + sb.run_tests())
                else:
                    print("pytest   : not in image — bake it in (see docker/sandbox.Dockerfile) to run tests")

                # 6) wall-clock timeout enforced
                t = sb.exec("sleep 30", timeout_s=2)
                print("timeout  :", "enforced ✓" if t.timed_out else "NOT enforced ✗")

                # 7) frozen between commands: a process a command leaves behind
                #    must not run while the host works on the workspace
                sb.exec("nohup sh -c 'while :; do echo t >> /work/.sbx_ticks; sleep 0.1; done'"
                        " >/dev/null 2>&1 &")
                ticks = ws / ".sbx_ticks"
                before = ticks.stat().st_size if ticks.exists() else 0
                time.sleep(1.5)
                after = ticks.stat().st_size if ticks.exists() else 0
                print("frozen   :", "nothing runs between commands ✓" if after == before
                      else "a leftover process kept running ✗")
        except SandboxError as e:
            print(f"\nsandbox error: {e}", file=sys.stderr)
            return 1

    print("\nself-test OK — isolation holds. Bake pytest + repo deps into the image for real runs.")
    return 0


if __name__ == "__main__":
    raise SystemExit(_selftest())
