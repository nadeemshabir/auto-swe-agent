"""
agent/loop.py
the ReAct reasoning loop — Reason → Act → Observe.

The agent is handed a task (e.g. a GitHub issue) and a workspace (a checked-out
repo). It drives a provider-agnostic LLM through a manual agentic loop:

    while not done and within budget:
        resp = provider.complete(system, messages, tools)   # Reason
        if resp wants tools:  run them (Act) -> feed results back (Observe)
        else:                 finish

Design goals (this file is the spine, so it is deliberately defensive):

  • Provider-agnostic     — talks only to agent.providers.LLMProvider.
  • Hard budgets          — caps on steps, cumulative tokens, and USD spend.
  • Sandboxed tools       — all file access is confined to the workspace root.
  • Fail-soft tools       — a tool error is returned to the model (is_error),
                            never crashes the loop; the model can recover.
  • Observable            — every step is recorded in a structured trace.

Sandboxing here is path-confinement only. Real isolation (no network,
read-only host FS, CPU/time limits) lands in agent/sandbox.py — the tool
handlers below are written so they can be swapped for sandboxed equivalents
without touching the loop.

Run a real task:   python -m agent.loop "Fix the off-by-one in paginate()" --workspace /path/to/repo
Offline self-test: python -m agent.loop            (exercises tools, no API key needed)
"""

from __future__ import annotations

import errno
import logging
import os
import re
import signal
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

# Load .env so that ANTHROPIC_API_KEY, LLM_PROVIDER, budget limits etc.
# are visible to os.getenv() throughout the process.
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / '.env')
except ImportError:
    pass  # python-dotenv not installed; user must export vars manually

try:
    from .providers import (
        ProviderError, ToolCall, ToolSpec, Usage,
        get_fallback_for_role, get_provider, get_provider_for_role,
    )
except ImportError:  # executed as a loose script rather than a package module
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from agent.providers import (
        ProviderError, ToolCall, ToolSpec, Usage,
        get_fallback_for_role, get_provider, get_provider_for_role,
    )


log = logging.getLogger("agent.loop")

# ── limits (tunable) ─────────────────────────────────────────────────────────
MAX_READ_BYTES        = 200_000   # cap a single read_file
MAX_WHOLE_FILE_BYTES  = 2_000_000 # cap a file search_code or edit_file reads whole
MAX_TOOL_RESULT_CHARS = 16_000    # cap any tool result before it hits context
READ_WINDOW_CHARS     = MAX_TOOL_RESULT_CHARS - 400   # file text per read_file part; room for its note
RUN_TESTS_TIMEOUT     = 300       # seconds
RETRIEVE_TOKEN_BUDGET = 4_000     # context packed per retrieve_context call
MAX_SEARCH_RESULTS    = 100       # cap search_code hits before truncation
HOST_TESTS_POLL_S     = 0.5       # how often a host-side test run checks that pytest is still running
HOST_TESTS_DRAIN_S    = 5.0       # how long it then waits for the rest of the output


# ── secret hygiene for host-side test execution ──────────────────────────────
# When the sandbox is OFF (the default), `run_tests` executes the target repo's
# own test code ON THE HOST in a child process — which by default inherits
# os.environ, including GITHUB_TOKEN, the LLM API keys, and the database URL.
# A malicious (or merely curious) test file can read and exfiltrate them,
# because the host has network access. The sandbox solves this properly
# (`--network none`, none of the worker's environment); this is the defence
# for the host path: pass tests a scrubbed copy of the environment instead
# of the real one.
#
# _scrubbed_env() returns a copy of os.environ with every secret-looking
# variable removed (a denylist by exact name AND by substring pattern). The
# rules live in agent/envscrub.py, which agent/github.py (host-side git) and
# agent/sandbox.py (the docker CLI) share.
try:
    from .envscrub import scrubbed_env as _scrubbed_env
except ImportError:  # executed as a loose script (see the imports above)
    from agent.envscrub import scrubbed_env as _scrubbed_env


def _kill_process_group(proc: subprocess.Popen) -> None:
    """SIGKILL every process left in the group that `proc` leads (it was
    started with start_new_session=True, so its pid is the group id). A
    group that is already gone is fine."""
    if not hasattr(os, "killpg"):        # not POSIX: there are no groups to kill
        if proc.poll() is None:
            proc.kill()
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError as e:                 # e.g. EPERM: nothing in it could be signalled
        log.warning("could not kill the process group of test run %d: %s", proc.pid, e)


def _run_host_tests(cmd: list[str], workspace: Path, timeout: float) -> tuple[int, str]:
    """Run a test command on the host, in `workspace`, and return its exit
    code and stdout + stderr (decoded as UTF-8, any invalid byte replaced,
    newlines normalized to \\n). Raises subprocess.TimeoutExpired after
    `timeout` seconds, and OSError if the command cannot start.

    The command runs in a session of its own, and whenever this returns or
    raises (a timeout, or an exception such as Celery's soft time limit) the
    whole process group is killed. Otherwise a process the repository's test
    code started in the background would outlive the run: it could change
    the workspace while the worker goes on with it (the file tools, the
    diff, the commit), and read the environment of the git commands that
    carry the GitHub credential (ls-remote, push).

    The output pipes are not waited on to close: a background process that
    inherited them would hold them open, so the run would hang until the
    timeout. Once pytest itself has exited, its group is killed and what is
    left in the pipes is collected. A process that moved to a process group
    of its own (setpgid, or setsid as a daemon does) escapes the kill; the
    output is then collected for HOST_TESTS_DRAIN_S at most."""
    # env=_scrubbed_env(): the repo's own test code runs here, on the host,
    # with network access. It must never see GITHUB_TOKEN or the LLM keys
    # (see _scrubbed_env above). With the sandbox the tests get none of the
    # worker's environment: the container is given only HOME=/tmp, and the
    # docker CLI a scrubbed copy (agent/sandbox.py, _docker_env). This is
    # the single highest-value line in this file.
    # PYTHONDONTWRITEBYTECODE=1: the run writes no .pyc, as in the sandbox.
    # Python rewrites a module's bytecode whenever the source's mtime
    # changed, which every checkout does, and pytest writes its rewritten
    # test modules. The clone ignores untracked bytecode
    # (agent.github.ignore_run_artifacts), but in a repository that tracks
    # its __pycache__ every rewritten .pyc went into the diff and the PR.
    proc = subprocess.Popen(cmd, cwd=str(workspace), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            env={**_scrubbed_env(), "PYTHONDONTWRITEBYTECODE": "1"},
                            start_new_session=True)
    deadline = time.monotonic() + timeout
    try:
        while True:
            wait = min(HOST_TESTS_POLL_S, deadline - time.monotonic())
            if wait <= 0:
                raise subprocess.TimeoutExpired(cmd, timeout)
            try:
                out, err = proc.communicate(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                if proc.poll() is None:
                    continue                    # pytest is still running
            # pytest has exited, but something it started holds its pipes.
            _kill_process_group(proc)
            try:
                out, err = proc.communicate(timeout=HOST_TESTS_DRAIN_S)
            except subprocess.TimeoutExpired as e:   # held from outside the group
                out, err = e.output, e.stderr
            break
        return proc.returncode, _decode_text(out or b"") + _decode_text(err or b"")
    finally:
        _kill_process_group(proc)
        try:
            proc.wait(timeout=HOST_TESTS_DRAIN_S)
        except subprocess.TimeoutExpired:
            log.warning("test run %d did not exit after SIGKILL", proc.pid)
        for pipe in (proc.stdout, proc.stderr):
            pipe.close()


# Red/Green evidence headings in the Coder's final summary. Tolerant of the
# heading level, the optional parenthetical, and trailing punctuation, because
# models are inconsistent about all three.
_EVIDENCE_HEADING_RE = re.compile(
    r"^[ \t]*#{1,6}[ \t]*(?P<kind>Red|Green)\b[^\n]*$",
    re.IGNORECASE | re.MULTILINE,
)


def _strip_code_fence(text: str) -> str:
    """Drop one wrapping ``` fence, if the model added one."""
    if not text.startswith("```"):
        return text
    body = text[3:]
    newline = body.find("\n")
    if newline != -1:
        body = body[newline + 1:]      # discard an info string like ```text
    if body.rstrip().endswith("```"):
        body = body.rstrip()[:-3]
    return body.strip()


DEFAULT_SYSTEM = """\
You are an autonomous software engineer working inside a single repository.

Goal: resolve the user's task by understanding the code, making the smallest
correct change, and verifying it with tests.

Finding code: use the most exact signal you have first, in this order.
1. KNOWN LOCATIONS, when the task has them: file:line positions taken from
   the issue's traceback and the names it quotes. Read those lines first.
2. The plan's files_to_touch and the REPOSITORY MAP: files ranked by how the
   code references each other, starting from what the issue mentions.
3. search_code for any exact name: identifiers, error messages, config keys.
4. retrieve_context: semantic search, for when you know what the code does
   but not what it is called. Its hits are similar text, not proof of
   relevance: confirm them with read_file.

Tools:
- search_code: exact/regex text search (grep). Use it for identifiers quoted
  in the issue or a stack trace, config constants, and non-Python files.
- read_file: read a file's exact contents before editing it. A long file
  comes back in parts; pass start_line to go straight to a line search_code
  found.
- edit_file: make a precise change (exact-string replacement, or create a new
  file by passing an empty old_string).
- run_tests: run the test suite (or a subset) to verify your change.
- list_dir: list a directory.

Working rules:
- Make the minimal change that fixes the task. Do not refactor unrelated code,
  reformat files, or add features that were not requested.
- Always read a file (and confirm the exact text) before you edit it.
- TEST-FIRST WORKFLOW: When the repair plan includes a test strategy:
    1. FIRST write the test(s) described in the plan's test_strategy.
    2. Run the test(s) and confirm they FAIL (Red). This proves the test
       describes behavior not yet implemented — whether it is a bug fix or
       a new feature. Record the failure output.
    3. THEN write the code fix / feature implementation.
    4. Run the test(s) again and confirm they PASS (Green).
    5. In your final summary, include both the Red (failing) and Green
       (passing) test outputs under these exact headings:
       ### Red (before fix)
       <paste failing test output here>
       ### Green (after fix)
       <paste passing test output here>
  If there is no test_strategy in the plan, just fix the code and run
  existing tests as usual.
- After editing, run the tests and fix any failures you introduced.
- You are running autonomously and cannot ask the user questions mid-task. For
  reversible decisions that follow from the task, just proceed.
- When the task is complete and tests pass, give a short summary of what you
  changed and why, then stop.
"""

# The prompt for a Coder built with retrieval=False (the eval harness's
# --no-retrieval arm): the same text without the step that points the model at
# a tool it does not have.
_RETRIEVE_CONTEXT_LINE = """\
4. retrieve_context: semantic search, for when you know what the code does
   but not what it is called. Its hits are similar text, not proof of
   relevance: confirm them with read_file.
"""
assert _RETRIEVE_CONTEXT_LINE in DEFAULT_SYSTEM   # else the no-retrieval prompt keeps it
NO_RETRIEVAL_SYSTEM = DEFAULT_SYSTEM.replace(_RETRIEVE_CONTEXT_LINE, "")


# ═════════════════════════════════════════════════════════════════════════════
# Budget controller
# ═════════════════════════════════════════════════════════════════════════════

@dataclass
class Budget:
    """Hard caps on a single run. `exhausted()` is checked before every model
    call; `record()` accrues usage after each one.
    Defaults are read from .env (MAX_STEPS, MAX_TOTAL_TOKENS, MAX_USD),
    falling back to safe hardcoded values."""
    max_steps: int = field(default_factory=lambda: int(os.getenv('MAX_STEPS', '30')))
    max_total_tokens: int = field(default_factory=lambda: int(os.getenv('MAX_TOTAL_TOKENS', '500000')))
    max_usd: float = field(default_factory=lambda: float(os.getenv('MAX_USD', '5.0')))

    steps: int = 0
    total: Usage = field(default_factory=Usage)
    spent_usd: float = 0.0

    def exhausted(self) -> str | None:
        if self.steps >= self.max_steps:
            return "max_steps"
        if self.total.input_tokens + self.total.output_tokens >= self.max_total_tokens:
            return "token_budget"
        if self.spent_usd >= self.max_usd:
            return "usd_budget"
        return None

    def describe(self, reason: str) -> str:
        """One line saying which cap stopped the run, for the issue comment.
        A budget stop otherwise reached the issue as "Reason: unknown"."""
        tokens = self.total.input_tokens + self.total.output_tokens
        if reason == "max_steps":
            return f"step limit reached: {self.steps} of {self.max_steps} model calls used (MAX_STEPS)."
        if reason == "token_budget":
            return (f"token budget used up: {tokens:,} of {self.max_total_tokens:,} "
                    f"tokens after {self.steps} model calls (MAX_TOTAL_TOKENS).")
        if reason == "usd_budget":
            return f"cost budget used up: ${self.spent_usd:.4f} of ${self.max_usd:.2f} (MAX_USD)."
        return reason

    def record(self, usage: Usage, cost: float) -> None:
        self.steps += 1
        self.total = self.total + usage
        self.spent_usd += cost


# ═════════════════════════════════════════════════════════════════════════════
# Tools — all file access confined to the workspace
# ═════════════════════════════════════════════════════════════════════════════
class ToolError(Exception):
    """A recoverable tool failure. Surfaced to the model as is_error, not raised
    out of the loop.

    Why a dedicated class: tool handlers need to distinguish an *expected*
    failure (bad path, file missing, ambiguous edit — things the model can see
    and correct on its next turn) from an *unexpected* bug in the tool itself.
    _dispatch() turns ToolError into a normal is_error result, while any other
    exception is logged as a tool bug. The loop never stops on a tool failure —
    only budgets, completion, refusal, or a provider error end a run."""

#makes sure LLM can't access files outside the workspace/repo
def _safe_path(workspace: Path, p: str | None) -> Path:
    """Resolve `p` (relative to workspace, or absolute) and refuse anything
    outside the workspace root — blocks path traversal (../../etc/passwd).

    Also refuses anything at or under a directory named .git, at the top
    level or nested, in any letter case. agent/github.py runs git ON THE HOST
    in this workspace, and git executes commands that a repository's config
    names (filter drivers, diff.external, an ext:: remote rewrite), so a
    .git/config written through edit_file, or a nested repository created
    with one, would run code as the worker. The check is on the resolved
    path, so a symlink into .git is refused too. Git never tracks a .git
    path component, in any case, so no repository content is lost to it."""
    if not p or not str(p).strip():
        raise ToolError("path is required")
    cand = Path(p)
    target = (cand if cand.is_absolute() else workspace / cand).resolve()
    if target != workspace and workspace not in target.parents:
        raise ToolError(f"path {p!r} escapes the workspace root")
    if any(part.lower() == ".git" for part in target.relative_to(workspace).parts):
        raise ToolError(f"path {p!r} is inside git metadata (.git), which the "
                        f"tools never read or write")
    return target


# ── checking the file actually opened ─────────────────────────────────────────
# _safe_path checks a path, and the tools open it a moment later. In between,
# code still running in the workspace can swap a directory on that path for a
# symlink: with the sandbox off, a process a host-side test run left behind
# (one that moved out of the run's process group, which _run_host_tests
# kills); the sandbox's container is paused while the tools run. Pointed
# outside the workspace, the swap would make the tools read or write a file
# there. Pointed at /proc/self, it would make them open the worker's own
# /proc files, where environ holds every secret. The kernel keeps that file
# even from the worker once it is non-dumpable and not root
# (workers/__init__.py), but a worker running as root, or a dumpable one
# (python -m agent.loop, the eval harness), would return it, and the
# world-readable ones stay readable to any worker.
# So the tools also check the file they actually opened. It is opened without
# following a symlink in its last component and without blocking (a FIFO
# swapped in would block the open until its other end was opened), and it
# must be a regular file (for the directory a new file goes into, a
# directory) whose real path, as the kernel reports it in /proc/self/fd, lies
# inside the workspace, outside any .git (in any letter case) and outside
# /proc, and which is not on the procfs mounted there either (_check_opened
# says why the path is not enough). Only then is it read or written, through
# that same descriptor. A symlink inside the workspace still works as before,
# because the tools open the path _safe_path resolved, which is the file it
# points to. (edit_file makes a new file's missing parent directories by
# path, before the check, so a swap can at most leave empty directories
# elsewhere; the file goes only into the directory checked.) Without
# /proc/self/fd (not Linux) only the path checks and the file-type check
# apply.
_OPEN_FLAGS = (getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
               | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOCTTY", 0)
               | getattr(os, "O_BINARY", 0))
_OPEN_TAKES_DIR_FD = os.open in os.supports_dir_fd      # not on Windows
try:                                     # the device of the procfs at /proc
    _PROC_DEV = os.stat("/proc/self").st_dev
except OSError:                          # no /proc (not Linux)
    _PROC_DEV = None


def _check_opened(fd: int, workspace: Path, shown: str, doing: str,
                  directory: bool = False) -> None:
    """Raise ToolError unless `fd` passes the checks described above."""
    st = os.fstat(fd)
    changed = ToolError(f"path {shown!r} changed while it was being {doing}")
    if not (stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode)):
        raise changed
    try:
        real = Path(os.readlink(f"/proc/self/fd/{fd}"))
    except OSError:
        if os.path.isdir("/proc/self/fd"):
            raise changed from None
        return                           # no /proc (not Linux)
    if real != workspace and workspace not in real.parents:
        raise changed
    if any(part.lower() == ".git" for part in real.relative_to(workspace).parts):
        raise changed
    # Nothing in a workspace is ever in /proc. By path, this covers a
    # workspace directory that was itself replaced by a symlink to
    # /proc/self before the tools were built: the path checks then pass, as
    # everything is "inside" it. By device, it covers what no path check
    # can: the path the kernel reports is the one in the mount namespace the
    # file was reached through. Code that ran in the workspace can make a
    # mount namespace of its own (where user namespaces are allowed), bind
    # procfs inside the workspace there, and swap in a symlink through
    # /proc/<pid>/root of its process; the worker's own /proc files then
    # show up as files in the workspace.
    if real.parts[:2] == ("/", "proc") or (_PROC_DEV is not None and st.st_dev == _PROC_DEV):
        raise ToolError(f"path {shown!r} is in /proc, which the tools never read or write")


def _open_checked(workspace: Path, path, flags: int, shown: str, doing: str,
                  dir_fd: int | None = None, directory: bool = False) -> int:
    """os.open `path` (with _OPEN_FLAGS) and return the descriptor once the
    file opened passes _check_opened; ToolError if it does not, OSError for
    an ordinary failure to open."""
    try:
        fd = os.open(path, flags | _OPEN_FLAGS, 0o666, dir_fd=dir_fd)
    except OSError as e:
        # A symlink in the last component (ELOOP; ENOTDIR for a directory),
        # or a FIFO or socket (ENXIO), where the path checks found a regular
        # file or a directory a moment ago.
        if e.errno in (errno.ELOOP, errno.ENXIO) or (directory and e.errno == errno.ENOTDIR):
            raise ToolError(f"path {shown!r} changed while it was being {doing}") from None
        raise
    try:
        _check_opened(fd, workspace, shown, doing, directory)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_checked(workspace: Path, target: Path, shown: str, limit: int) -> bytes:
    """At most `limit` bytes of the file at `target`, read through a checked
    descriptor (_open_checked)."""
    fd = _open_checked(workspace, target, os.O_RDONLY, shown, "read")
    with os.fdopen(fd, "rb") as fh:
        return fh.read(limit)


def _write_checked(workspace: Path, target: Path, shown: str, data: bytes) -> None:
    """Replace the contents of the existing file at `target` with `data`,
    through a checked descriptor: it is truncated after the check, never by
    the open."""
    fd = _open_checked(workspace, target, os.O_WRONLY, shown, "written")
    with os.fdopen(fd, "wb") as fh:
        fh.truncate(0)
        fh.write(data)


def _create_checked(workspace: Path, target: Path, shown: str, data: bytes) -> None:
    """Create the file `target` holding `data`; its directory must exist.
    The directory is opened and checked first, and the file is created
    relative to that descriptor, exclusively and without following a
    symlink, so it can only appear in the directory that was checked.
    FileExistsError if the name is taken."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _OPEN_FLAGS
    if not _OPEN_TAKES_DIR_FD:                   # the path checks only
        fd = os.open(target, flags, 0o666)
    else:
        dir_fd = _open_checked(workspace, target.parent,
                               os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
                               shown, "created", directory=True)
        try:
            fd = os.open(target.name, flags, 0o666, dir_fd=dir_fd)
        finally:
            os.close(dir_fd)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


#if output is very big then truncate it to last {limit} chars, because those are the ones which actually matter
def _tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"... [truncated to last {limit} chars]\n" + text[-limit:]


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated to first {limit} chars]"

def _as_line_no(value, name: str) -> int | None:
    """A model-supplied line number: None when absent, else an int >= 1."""
    if value is None or value == "":
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be a whole number, got {value!r}")
    return max(n, 1)


def _window_lines(text: str, start, end, *, path, byte_capped: bool = False) -> str:
    """The part of a file read_file returns: lines start..end, cut on a line
    boundary so the whole result fits under MAX_TOOL_RESULT_CHARS.

    Why: _dispatch clips every tool result to its first MAX_TOOL_RESULT_CHARS
    chars. A file longer than that used to come back as its head, every time,
    with nothing telling the model how to see the rest: a Coder looking for a
    class at line 806 of an 850-line file re-read the file nine times and
    spent its whole token budget without making one edit. A
    file that fits is returned unchanged, byte for byte; one that does not
    ends with a note naming the lines shown and the start_line for the next
    part. Lines are never numbered: edit_file needs the text exact."""
    start = _as_line_no(start, "start_line")
    end = _as_line_no(end, "end_line")
    lines = text.splitlines(keepends=True)
    total = len(lines)
    first = start or 1
    if total == 0:
        return text
    if first > total:
        raise ToolError(f"start_line {first} is past the end of {path} ({total} lines)")
    last_wanted = min(end, total) if end is not None else total
    if last_wanted < first:
        raise ToolError(f"end_line {end} is before start_line {first}")

    if first == 1 and last_wanted == total and len(text) <= READ_WINDOW_CHARS:
        if byte_capped:
            text += f"\n... [file truncated at {MAX_READ_BYTES} bytes]"
        return text

    out, used, last = [], 0, first - 1
    for i in range(first - 1, last_wanted):
        line = lines[i]
        if used + len(line) > READ_WINDOW_CHARS:
            if not out:   # one line longer than the window: show its start
                out.append(_clip(line, READ_WINDOW_CHARS) + "\n")
                last = i + 1
            break
        out.append(line)
        used += len(line)
        last = i + 1

    body = "".join(out)
    if not body.endswith("\n"):
        body += "\n"
    note = f"... [showing lines {first}-{last} of {total} in {path}"
    if last < last_wanted:
        note += f"; call read_file with start_line={last + 1} for the next part"
    note += "]"
    if byte_capped and last == total:
        note += f"\n... [file truncated at {MAX_READ_BYTES} bytes]"
    return body + note


def _decode_text(data: bytes) -> str:
    """Decode as UTF-8 with newlines normalized to LF. The tools read and
    write bytes, never text mode, so the OS never rewrites line endings — the
    model always sees \\n, so its \\n-based edits match regardless of
    platform; what they write is UTF-8 with LF endings."""
    return data.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")

#imports retrieval module when needed - lazy import otherwise it will import the whole module every time when called. + it handles the import error also
def _load_retrieval():
    """Lazy import — retrieval pulls in heavy ML deps and a Chroma client."""
    try:
        from . import retrieval
    except ImportError:
        from agent import retrieval
    return retrieval


def default_tools(workspace: Path, sandbox=None,
                  retrieval: bool = True) -> dict[str, tuple[ToolSpec, "callable"]]:
    """Build the default tool set bound to `workspace`.
    Returns name -> (spec, handler). A handler takes the model's args dict and
    returns a string, or raises ToolError.

    If `sandbox` (an agent.sandbox.Sandbox) is given, `run_tests` is dispatched
    into the hardened container instead of running on the host — the only piece
    that executes untrusted repo code. Everything else (retrieval, reads, edits,
    listing) stays host-side against the workspace, as designed.

    `retrieval=False` leaves semantic retrieval out entirely: no
    retrieve_context tool, and edit_file does not re-index the files it
    changes, so nothing reads or writes the vector index. The eval harness's
    --no-retrieval arm uses it; the pipeline keeps the default."""

    # retrieve_context — semantic search over the indexed codebase.
    # Takes `query` (required) and `k` (optional, default 8 = max chunks).
    # Embeds the query with the local sentence-transformers model (no API
    # call, no network) and searches the ChromaDB vector store; returns a
    # token-budgeted context string (see agent/retrieval.py).
    def retrieve_context(args: dict) -> str:
        query = args.get("query")
        if not query:
            raise ToolError("query is required")
        try:
            k = int(args.get("k", 8))
        except (TypeError, ValueError):
            raise ToolError("k must be an integer")
        if k < 1:
            raise ToolError("k must be >= 1")
        try:
            retrieval_mod = _load_retrieval()
        except ImportError as e:
            raise ToolError(f"retrieval is unavailable (missing dependency): {e}")
        try:
            ctx = retrieval_mod.assemble_context(
                query, repo=str(workspace), k=k,
                token_budget=RETRIEVE_TOKEN_BUDGET,
            )
        except Exception as e:
            raise ToolError(f"retrieval failed: {e}")
        return ctx or "(no relevant code found — try another query, or index the repo first)"
        
    #read file tool - it reads the file and returns the content of the file
    # it takes path as argument
    # it returns the content of the file in the form of string
    # path is required
    # if the file is not found it will raise ToolError
    # if the file is not a file it will raise ToolError
    def read_file(args: dict) -> str:
        target = _safe_path(workspace, args.get("path"))
        if not target.exists():
            raise ToolError(f"file not found: {args.get('path')}")
        if not target.is_file():
            raise ToolError(f"not a file: {args.get('path')}")
        try:
            # Never more than is shown: a sparse file costs no disk to plant
            # in the workspace, yet reading it whole allocates its full size.
            # The file actually opened is checked too (_open_checked).
            data = _read_checked(workspace, target, args.get("path"), MAX_READ_BYTES + 1)
        except OSError as e:
            raise ToolError(f"could not read {args.get('path')}: {e}")
        truncated = len(data) > MAX_READ_BYTES
        text = _decode_text(data[:MAX_READ_BYTES])
        return _window_lines(text, args.get("start_line"), args.get("end_line"),
                             path=args.get("path"), byte_capped=truncated)

    #edit file tool - it edits the file and returns the content of the file
    # it takes path, old_string and new_string as arguments
    # it returns the content of the file in the form of string
    # path is required
    # old_string is required
    # new_string is optional and it defaults to ""
    def edit_file(args: dict) -> str:
        path = args.get("path")
        old = args.get("old_string", "")
        new = args.get("new_string", "") or ""
        target = _safe_path(workspace, path)

        def _refresh_index(p: Path) -> None:
            """Best-effort re-index of an edited file, so retrieve_context
            tracks the working tree rather than the clone-time snapshot. A
            failure here must never fail the edit — the edit is already on
            disk, which is the part that matters. Skipped when the tool set
            was built without retrieval."""
            if not retrieval:
                return
            try:
                retrieval_mod = _load_retrieval()
                retrieval_mod.index_file(str(p), str(workspace))
            except Exception as e:
                log.debug("post-edit re-index of %s skipped: %s", p, e)

        if old == "":                      # create a new file
            already_exists = ToolError(
                f"{path} already exists; to modify it pass the exact text to "
                f"replace as old_string"
            )
            if target.exists():
                raise already_exists
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                raise ToolError(f"could not create {path}: {e}")
            try:
                # In the directory checked after opening it (_create_checked).
                _create_checked(workspace, target, path, new.encode("utf-8"))
            except FileExistsError:
                raise already_exists from None
            except OSError as e:
                raise ToolError(f"could not create {path}: {e}")
            _refresh_index(target)
            return f"created {path} ({len(new)} bytes)"

        if not target.exists():
            raise ToolError(f"file not found: {path}")
        # Only a regular file of bounded size is read whole and rewritten.
        # Code that ran in the workspace can leave a FIFO there (git cannot
        # store one), and opening it blocks until something writes to it,
        # which nothing does while the sandbox is paused; or a sparse file,
        # which costs no disk but claims any size. Both checks are made again
        # on the file actually opened (_open_checked, and the read's limit).
        if not target.is_file():
            raise ToolError(f"not a file: {path}")

        def too_large(size) -> ToolError:
            return ToolError(f"{path} is too large to edit ({size} bytes; "
                             f"the limit is {MAX_WHOLE_FILE_BYTES})")

        try:
            size = target.stat().st_size
            if size > MAX_WHOLE_FILE_BYTES:
                raise too_large(size)
            data = _read_checked(workspace, target, path, MAX_WHOLE_FILE_BYTES + 1)
        except OSError as e:
            raise ToolError(f"could not read {path}: {e}")
        if len(data) > MAX_WHOLE_FILE_BYTES:      # it grew after the stat
            raise too_large(f"more than {MAX_WHOLE_FILE_BYTES}")
        content = _decode_text(data)
        count = content.count(old)
        if count == 0:
            raise ToolError(
                "old_string not found — it must match the file exactly, "
                "including whitespace and indentation"
            )
        if count > 1:
            raise ToolError(
                f"old_string matches {count} places; add surrounding context so "
                f"it is unique"
            )
        try:
            _write_checked(workspace, target, path, content.replace(old, new, 1).encode("utf-8"))
        except OSError as e:
            raise ToolError(f"could not write {path}: {e}")
        _refresh_index(target)
        return f"edited {path} (1 replacement)"

    #run tests tool - it runs the tests and returns the output of the tests
    # it takes target as argument
    # it returns the output of the tests in the form of string
    # target is optional and it defaults to ""
    def run_tests(args: dict) -> str:
        target = args.get("target") or ""

        # Sandboxed path: dispatch into the isolated container (untrusted code).
        if sandbox is not None:
            try:
                from .sandbox import SandboxError
            except ImportError:
                from agent.sandbox import SandboxError
            try:
                return sandbox.run_tests(target or None)
            except SandboxError as e:
                # a sandbox/daemon failure is a recoverable tool error — the
                # model sees it and can adapt.
                raise ToolError(f"sandbox error: {e}")

        target_arg = str(_safe_path(workspace, target)) if target else str(workspace)

        # Use the workspace's own venv Python if it exists, so tests run
        # with the correct dependencies — not the agent's own venv.
        ws_python = workspace / '.venv' / 'bin' / 'python'
        if not ws_python.exists():
            ws_python = workspace / '.venv' / 'Scripts' / 'python.exe'  # Windows
        python = str(ws_python) if ws_python.exists() else sys.executable

        cmd = [python, "-m", "pytest", "-q", target_arg]
        try:
            # With the scrubbed environment, in a session of its own whose
            # processes are all killed when it ends (_run_host_tests).
            returncode, out = _run_host_tests(cmd, workspace, RUN_TESTS_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise ToolError(f"tests timed out after {RUN_TESTS_TIMEOUT}s")
        except (FileNotFoundError, OSError) as e:  # pragma: no cover
            raise ToolError(f"could not launch pytest: {e}")
        return f"exit code: {returncode}\n{_tail(out, MAX_TOOL_RESULT_CHARS)}"
    
    # search_code — exact / regex text search across the workspace.
    #
    # The cheapest, most reliable tool in any coding agent. It reads the files
    # directly and needs no index, so it works whether or not semantic
    # indexing succeeded, and it finds text the semantic index never holds:
    # files in no chunked language (config files, Markdown, shell scripts)
    # and code that is in no chunk, such as an `if __name__ == "__main__":`
    # block. See docs/retrieval.md (exact-text search). Pure Python so it
    # needs no grep/rg binary and works identically on every platform.
    def search_code(args: dict) -> str:
        pattern = args.get("pattern")
        if not pattern or not str(pattern).strip():
            raise ToolError("pattern is required")
        try:
            rx = re.compile(pattern)
        except re.error as e:
            raise ToolError(f"invalid regex: {e}")

        root = _safe_path(workspace, args.get("path") or ".")
        if root.is_file():
            candidates = [root]
        elif root.is_dir():
            skip = {".venv", "venv", "__pycache__", ".git", "node_modules",
                    ".chroma", ".embedding_cache", ".mypy_cache",
                    ".pytest_cache", ".tox", "dist", "build", ".eggs"}
            candidates = []
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in skip]
                for fname in sorted(filenames):
                    candidates.append(Path(dirpath) / fname)
        else:
            raise ToolError(f"path not found: {args.get('path')}")

        hits: list[str] = []
        truncated = False
        ws_real = workspace.resolve()
        for f in candidates:
            # A symlink, committed (git stores them) or made by code that ran
            # in the workspace, can point at any file the worker can read,
            # and read_file refuses it (_safe_path), so the search must not
            # read it either. os.walk does not follow symlinked directories;
            # this skips symlinked files, and anything else that resolves
            # outside the workspace. A link to another workspace file adds
            # nothing: that file is searched under its own path (unless it
            # sits in a skipped directory).
            if f.is_symlink() or not f.resolve().is_relative_to(ws_real):
                continue
            try:
                st = f.stat()
                # Regular files only: a FIFO, which code that ran in the
                # workspace can leave (git cannot store one), blocks the read
                # until something writes to it, and nothing does while the
                # sandbox is paused. Huge files are skipped (likely data or
                # binaries; a sparse one costs no disk to plant). The file
                # actually opened is checked again, so one swapped in after
                # these checks is skipped too (_open_checked).
                if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_WHOLE_FILE_BYTES:
                    continue
                data = _read_checked(workspace, f, str(f), MAX_WHOLE_FILE_BYTES + 1)
            except (OSError, ToolError):
                continue
            if len(data) > MAX_WHOLE_FILE_BYTES:       # it grew after the stat
                continue
            text = data.decode("utf-8", "replace")
            if "\x00" in text[:1024]:
                continue               # binary
            rel = f.relative_to(workspace).as_posix()
            for lineno, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    hits.append(f"{rel}:{lineno}: {line.strip()[:200]}")
                    if len(hits) >= MAX_SEARCH_RESULTS:
                        truncated = True
                        break
            if truncated:
                break

        if not hits:
            return "(no matches)"
        out = "\n".join(hits)
        if truncated:
            out += f"\n... [stopped at {MAX_SEARCH_RESULTS} matches — narrow the pattern or path]"
        return out

    #list directory tool - it lists the directory and returns the content of the directory
    # it takes path as argument
    # it returns the content of the directory in the form of string
    # path is optional and it defaults to "."
    def list_dir(args: dict) -> str:
        target = _safe_path(workspace, args.get("path", "."))
        if not target.is_dir():
            raise ToolError(f"not a directory: {args.get('path')}")
        skip = {".venv", "__pycache__", ".git", "node_modules", ".chroma", ".embedding_cache"}
        out = []
        try:
            children = sorted(target.iterdir())
        except OSError as e:
            raise ToolError(f"could not list {args.get('path')}: {e}")
        for child in children:
            if child.name in skip:
                continue
            out.append(child.name + ("/" if child.is_dir() else ""))
            if len(out) >= 500:
                out.append("... [more entries omitted]")
                break
        return "\n".join(out) or "(empty)"

    tools = {
        "retrieve_context": (
            ToolSpec(
                "retrieve_context",
                "Semantic search over the repository. Returns the code chunks "
                "most similar to a natural-language query. Use it when you know "
                "what the code does but not what it is called; for a known "
                "file, line or name, read_file and search_code are exact.",
                {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "What to search for."},
                        "k": {"type": "integer", "description": "Max chunks (default 8)."},
                    },
                    "required": ["query"],
                },
            ),
            retrieve_context,
        ),
        "read_file": (
            ToolSpec(
                "read_file",
                "Read a file's exact contents. Always read before editing. "
                "A long file comes back in parts: the result then ends with a "
                "note giving the line range shown and the start_line to pass "
                "for the next part. To see a definition that search_code "
                "found at line N, pass start_line a little before N.",
                {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Repo-relative path."},
                        "start_line": {"type": "integer",
                                       "description": "First line to return, counted from 1. Default 1."},
                        "end_line": {"type": "integer",
                                     "description": "Last line to return (inclusive). Default: as many as fit."},
                    },
                    "required": ["path"],
                },
            ),
            read_file,
        ),
        "edit_file": (
            ToolSpec(
                "edit_file",
                "Make a precise edit by replacing old_string with new_string "
                "(old_string must match exactly and be unique). To create a new "
                "file, pass an empty old_string and the full contents as new_string.",
                {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Repo-relative path."},
                        "old_string": {"type": "string", "description": "Exact text to replace; empty to create a file."},
                        "new_string": {"type": "string", "description": "Replacement text."},
                    },
                    "required": ["path", "new_string"],
                },
            ),
            edit_file,
        ),
        "search_code": (
            ToolSpec(
                "search_code",
                "Search file contents with a regular expression (like grep). "
                "Returns file:line: matched-line. Use this for exact "
                "identifiers, error messages from stack traces, config "
                "constants, and anything in non-Python files — it finds "
                "literal text that semantic search can miss.",
                {
                    "type": "object",
                    "properties": {
                        "pattern": {"type": "string",
                                    "description": "Regular expression to search for."},
                        "path": {"type": "string",
                                 "description": "Optional file or directory to search (default: whole repo)."},
                    },
                    "required": ["pattern"],
                },
            ),
            search_code,
        ),
        "run_tests": (
            ToolSpec(
                "run_tests",
                "Run the test suite with pytest. Optionally pass a target path to "
                "run a subset. Returns the exit code and output.",
                {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string", "description": "Optional file/dir/node id; empty runs all."},
                    },
                },
            ),
            run_tests,
        ),
        "list_dir": (
            ToolSpec(
                "list_dir",
                "List the entries of a directory in the repository.",
                {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Repo-relative dir (default '.')."},
                    },
                },
            ),
            list_dir,
        ),
    }
    if not retrieval:
        del tools["retrieve_context"]
    return tools


# ═════════════════════════════════════════════════════════════════════════════
# Independent test execution (used by the orchestrator's verification gate)
# ═════════════════════════════════════════════════════════════════════════════

def run_test_suite(workspace: str | Path, sandbox=None,
                   timeout: int = RUN_TESTS_TIMEOUT) -> tuple[int, str]:
    """Run the workspace's test suite and return (exit_code, output).

    This is the orchestrator's own, deterministic test run — NOT a tool the
    model calls. It exists because `RunResult.status == "completed"` only means
    the model *stopped*; nothing in the loop enforces that it ran the tests
    after its last edit, or that they passed. The orchestrator calls this
    before the Planner (baseline) and after the Coder (verification), and
    compares the two, so a PR can carry evidence the agent did not write
    (docs/workflow_webhook_to_pr.md, Stages 3b and 6b).

    Exit-code conventions follow pytest: 0 = all passed, 5 = no tests
    collected. A timeout or launch failure returns -1 with the reason in the
    output. Never raises.
    """
    workspace = Path(workspace).resolve()

    if sandbox is not None:
        try:
            raw = sandbox.run_tests(None, timeout_s=timeout)
            # Sandbox output format: "exit code: N\n<output>", with a
            # "TIMED OUT — " prefix when its time limit killed the run (exit
            # code 124 or 137 after the whole limit; a run the kernel killed
            # sooner, out of memory say, keeps its 137 as a failed suite). A
            # run that never finished says nothing about the suite, so it is
            # -1, the same as a host-side timeout: for the baseline that
            # means no baseline to compare against, not a red one.
            first, _, rest = raw.partition("\n")
            if first.startswith("TIMED OUT"):
                return (-1, f"verification run timed out after {timeout}s\n{rest}")
            m = re.search(r"exit code:\s*(-?\d+)", first)
            return (int(m.group(1)) if m else -1, rest)
        except Exception as e:
            return (-1, f"sandbox verification failed: {e}")

    ws_python = workspace / '.venv' / 'bin' / 'python'
    if not ws_python.exists():
        ws_python = workspace / '.venv' / 'Scripts' / 'python.exe'
    python = str(ws_python) if ws_python.exists() else sys.executable

    try:
        # Scrubbed environment, own session, group killed at the end, as for
        # the run_tests tool (_run_host_tests).
        returncode, out = _run_host_tests([python, "-m", "pytest", "-q", str(workspace)],
                                          workspace, timeout)
    except subprocess.TimeoutExpired:
        return (-1, f"verification run timed out after {timeout}s")
    except (FileNotFoundError, OSError) as e:
        return (-1, f"could not launch pytest for verification: {e}")
    return (returncode, _tail(out, MAX_TOOL_RESULT_CHARS))


# ═════════════════════════════════════════════════════════════════════════════
# Result
# ═════════════════════════════════════════════════════════════════════════════

#dataclass for storing the result of the run
@dataclass
class RunResult:
    status: str            # completed | refused | max_steps | token_budget
                          #  | usd_budget | max_tokens | provider_error
                          #  | index_error | error
    final_text: str
    steps: list[dict]
    budget: Budget

    def summary(self) -> str:
        """
        Return a one-line summary of the run.
        """
        b = self.budget
        return (
            f"[{self.status}] steps={b.steps} "
            f"tokens={b.total.input_tokens + b.total.output_tokens} "
            f"cost=${b.spent_usd:.4f}"
        )

 
# ═════════════════════════════════════════════════════════════════════════════
# The agent
# ═════════════════════════════════════════════════════════════════════════════


class ReActAgent:
    def __init__(
        self,
        workspace: str | Path = ".",
        provider=None,
        budget: Budget | None = None,
        system: str | None = None,
        tools: dict | None = None,
        max_output_tokens: int = 8_192,
        auto_index: bool = False,
        sandbox=None,
        on_model_switch=None,
        retrieval: bool = True,
    ) -> None:
        self.workspace = Path(workspace).resolve()
        if not self.workspace.is_dir():
            raise ValueError(f"workspace is not a directory: {self.workspace}")
        # The Coder is a role like any other: CODER_PROVIDER / CODER_MODEL, then
        # LLM_*, then a non-empty default. This is the loop that spends most of
        # the tokens, so it is usually the one to run cheap.
        self._provider_was_supplied = provider is not None
        self._fallback_used = False
        # Called as (agent_name, old_model, new_model, reason) when the model is
        # swapped mid-run. The orchestrator uses it to comment on the issue, so
        # a silent degradation becomes visible to whoever opened it.
        self.on_model_switch = on_model_switch
        self.provider = provider or get_provider_for_role("coder")
        self.budget = budget or Budget()
        # retrieval=False builds a Coder with no semantic retrieval at all: no
        # retrieve_context tool, no prompt line pointing at it, no re-index on
        # edit (default_tools). Explicit `system` / `tools` still win.
        self.system = system or (DEFAULT_SYSTEM if retrieval else NO_RETRIEVAL_SYSTEM)
        self.max_output_tokens = max_output_tokens
        self.tools = tools or default_tools(self.workspace, sandbox=sandbox,
                                            retrieval=retrieval)
        self._specs = [spec for spec, _ in self.tools.values()]
        # auto_index: parse + embed the workspace (local sentence-transformers
        # model) into ChromaDB before the run, so retrieve_context has data.
        self._auto_index = auto_index
        # Multi-agent: when set by run_with_plan(), the Coder logs a warning
        # if it edits a file not in this list.  Non-blocking — the edit still
        # proceeds, but the deviation is visible in the step trace.
        self._files_to_touch: list[str] | None = None
        # Edits outside files_to_touch, in order, recorded when the edit_file
        # call is dispatched (so a failed edit is recorded too). The
        # orchestrator lists them in the PR body; a successful edit also gets
        # a [PLAN DEVIATION] note on its result, which is how the model and
        # the step trace see it.
        self.plan_deviations: list[str] = []
        # Most recent run_tests output, at full length. The step trace clips
        # tool results to 300 chars, which is too short to review against, so
        # the Reviewer reads this instead of the Coder's prose summary.
        self.last_test_output: str = ""

    def _announce(self, old_model: str, new_model: str, err: Exception) -> None:
        """Tell the caller a model swap happened, so it can surface it.

        The agent deliberately knows nothing about GitHub — the orchestrator
        passes a callback that posts an issue comment. A failure here must never
        affect the run, so it is swallowed.
        """
        if self.on_model_switch is None:
            return
        try:
            self.on_model_switch("Coder", old_model, new_model, str(err))
        except Exception:
            log.warning("could not announce model switch", exc_info=True)

    def _switch_to_fallback(self, err: Exception) -> bool:
        """Swap in the fallback model mid-run. True if the caller should retry.

        Only ever fires once per run, and only when this agent resolved its own
        provider — an explicitly supplied provider means the caller wants that
        one, and silently switching would surprise them (and would make offline
        tests reach the network).

        The fallback stays on the same *provider*, so the accumulated `messages`
        list — whose entries are in that vendor's native format — remains valid.
        Crossing vendors mid-conversation would corrupt the history.
        """
        if self._fallback_used or self._provider_was_supplied:
            return False
        self._fallback_used = True
        try:
            fallback = get_fallback_for_role("coder")
        except Exception:
            return False
        if fallback is None:
            return False
        old_model = getattr(self.provider, "model", "?")
        new_model = getattr(fallback, "model", "?")
        log.warning("coder: %s — switching from %r to %r and continuing",
                    err, old_model, new_model)
        self.provider = fallback
        self._announce(old_model, new_model, err)
        return True

    def _plan_deviation(self, path: str | None) -> str | None:
        """Return a description if `path` is outside the plan's files_to_touch.

        Paths are compared after resolving them against the workspace, because
        the Planner writes "src/parser.py" while the model may pass
        "./src/parser.py" or an absolute path — a plain string comparison flags
        all three as deviations and the guardrail cries wolf.

        Resolution alone is not enough. The Planner can also name a file with a
        LEADING prefix that isn't part of the repo-relative path — "repo/x.py"
        when it saw an absolute workspace path in its retrieved context. That
        resolves a level too deep, matches nothing, and flags every edit. So
        after the exact check we compare path components suffix-wise, which
        makes "repo/x.py", "x.py" and "./x.py" all agree while still
        distinguishing "src/utils.py" from "tests/utils.py".

        The suffix rule is deliberately the loose direction: this guardrail is
        advisory (it annotates the trace and tells the model), so a missed
        deviation is far cheaper than a false one that trains the Coder to
        ignore the warning.

        Returns None when the edit is in-plan, when no plan was supplied, or
        when the plan named no files (an empty list constrains nothing).
        """
        if not path or not self._files_to_touch:
            return None
        try:
            target = _safe_path(self.workspace, path)
        except ToolError:
            return None   # the handler will reject it with a better message

        allowed = set()
        for entry in self._files_to_touch:
            try:
                allowed.add(_safe_path(self.workspace, entry))
            except ToolError:
                continue  # a plan path outside the workspace can never match
        if target in allowed:
            return None

        rel = target.relative_to(self.workspace) if self.workspace in target.parents else target
        if self._matches_loosely(rel, self._files_to_touch):
            return None

        return (f"edited {rel}, which the plan did not list in files_to_touch "
                f"({', '.join(self._files_to_touch)})")

    @staticmethod
    def _matches_loosely(rel: Path, entries: list[str]) -> bool:
        """True if `rel` is the same file as some plan entry, ignoring a
        leading prefix on either side. Compares whole path components, so
        'utils.py' never matches 'my_utils.py'."""
        target = tuple(p for p in PurePosixPath(rel.as_posix()).parts if p != ".")
        if not target:
            return False
        for entry in entries:
            parts = tuple(p for p in PurePosixPath(entry).parts if p != ".")
            if not parts:
                continue
            n = min(len(parts), len(target))
            if parts[-n:] == target[-n:]:
                return True
        return False

    # ── tool dispatch ─────────────────────────────────────────────────────────
    #tool dispatch: a function that takes a tool call and returns the result of the tool call
    def _dispatch(self, call: ToolCall) -> tuple[str, bool]:
        """Run one tool. Returns (content, is_error). Never raises."""
        entry = self.tools.get(call.name)
        if entry is None:
            return (f"unknown tool: {call.name}", True)
        _, handler = entry

        # Multi-agent guardrail: flag (don't block) an edit to a file outside
        # the Planner's files_to_touch list.
        deviation = None
        if call.name == "edit_file" and self._files_to_touch is not None:
            deviation = self._plan_deviation((call.args or {}).get("path"))
            if deviation:
                log.warning("coder deviated from the plan: %s", deviation)
                self.plan_deviations.append(deviation)

        try:
            result = handler(call.args or {})
            content = _clip(str(result), MAX_TOOL_RESULT_CHARS)
            if call.name == "run_tests":
                self.last_test_output = content
            if deviation:
                # Surface the deviation to the model AND into the step trace
                # (plan_deviations, recorded above, feeds the PR body) — the
                # guardrail's job is to flag scope creep back rather than let
                # it pass silently, and a log line reaches nobody.
                content = f"{content}\n\n[PLAN DEVIATION] {deviation}"
            return (content, False)
        except ToolError as e:
            return (str(e), True)
        except Exception as e:  # defensive: a buggy tool must not kill the loop
            log.exception("tool %s crashed", call.name)
            return (f"tool '{call.name}' failed unexpectedly: {e}", True)

    # ── main loop ─────────────────────────────────────────────────────────────
    #the main loop of the agent that takes a task and returns the result of the task
    #takes a task as a string and returns a RunResult object
    #uses the provider, tools, budget, system prompt, and max_output_tokens to complete the task
    
    def run(self, task: str) -> RunResult:
        if not task or not task.strip():
            raise ValueError("task must be a non-empty string")

        if self._auto_index:
            log.info("indexing workspace %s ...", self.workspace)
            try:
                self._load_and_index()
            except Exception as e:
                log.error("indexing failed: %s", e)
                return RunResult("index_error", f"failed to index workspace: {e}", [], self.budget)

        messages = [self.provider.user_message(task)]
        steps: list[dict] = []
        final_text = ""

        while True:
            reason = self.budget.exhausted()
            if reason:
                log.warning("budget exhausted: %s", reason)
                return RunResult(reason, final_text or self.budget.describe(reason),
                                 steps, self.budget)

            try:
                resp = self.provider.complete(
                    system=self.system,
                    messages=messages,
                    tools=self._specs,
                    max_tokens=self.max_output_tokens,
                )
            except ProviderError as e:
                # Don't discard the run over a provider outage. The message
                # history and the edits already on disk are real work — a run
                # that dies at step 8 has spent real money and produced nothing.
                # Swap to a fallback model once and carry on with the same
                # conversation.
                if self._switch_to_fallback(e):
                    continue
                log.error("provider error: %s", e)
                return RunResult("provider_error", str(e), steps, self.budget)
            except Exception as e:  # unexpected SDK / parsing failure
                log.exception("unexpected error during model call")
                return RunResult("error", f"unexpected error: {e}", steps, self.budget)

            try:
                cost = self.provider.cost_usd(resp.usage)
            except Exception:
                cost = 0.0   # a pricing glitch must never break a run
            self.budget.record(resp.usage, cost)

            try:
                messages.append(self.provider.assistant_turn(resp))
            except Exception as e:
                log.error("could not append assistant turn: %s", e)
                return RunResult("provider_error", f"malformed provider response: {e}", steps, self.budget)

            if resp.text:
                final_text = resp.text

            step = {
                "n": self.budget.steps,
                "stop_reason": resp.stop_reason,
                "text": _clip(resp.text, 500),
                "input_tokens": resp.usage.input_tokens,
                "output_tokens": resp.usage.output_tokens,
                "tools": [],
            }

            # refusal — surface and stop
            if resp.stop_reason == "refusal":
                steps.append(step)
                return RunResult("refused", final_text or "(model refused)", steps, self.budget)

            # tool calls — Act, then Observe
            if resp.tool_calls:
                results = []
                for call in resp.tool_calls:
                    content, is_error = self._dispatch(call)
                    results.append((call, content, is_error))
                    step["tools"].append({
                        "name": call.name,
                        "args": call.args,
                        "is_error": is_error,
                        "result": _clip(content, 300),
                    })
                try:
                    messages.append(self.provider.tool_result_message(results))
                except Exception as e:
                    log.error("could not build tool results: %s", e)
                    return RunResult("provider_error", f"could not return tool results: {e}", steps, self.budget)
                steps.append(step)
                continue

            # server-side pause (rare without server tools) — resume by re-calling
            if resp.stop_reason == "pause_turn":
                steps.append(step)
                continue

            # end_turn / max_tokens / stop_sequence — done
            steps.append(step)
            status = "max_tokens" if resp.stop_reason == "max_tokens" else "completed"
            return RunResult(status, final_text, steps, self.budget)

    def _load_and_index(self) -> None:
        retrieval = _load_retrieval()
        retrieval.index_repo(str(self.workspace))

    # ── multi-agent: plan-aware run ───────────────────────────────────────────

    def run_with_plan(self, task: str, plan, repo_map: str = "",
                      known_locations: str = "") -> RunResult:
        """Run the Coder agent with a structured Planner output as context.

        The plan is injected into the task string as structured context so the
        Coder follows the Planner's analysis.  The Coder's existing ReAct loop
        is reused unchanged — only the input is enriched.

        Parameters
        ----------
        task : str
            The original task string (e.g. from Issue.to_task()).
        plan : PlannerOutput
            The Planner agent's structured analysis.
        repo_map : str, optional
            Ranked structural map (agent.repomap). Included once in the task
            so the Coder starts with the repo's layout instead of discovering
            it one list_dir at a time — and still has it when names are
            unhelpful and retrieve_context misleads.
        known_locations : str, optional
            The KNOWN LOCATIONS block (agent.localize.extract_locations), the
            same one the Planner saw. Placed before the map: the system prompt
            tells the Coder to check exact locations first, so it needs them.

        Returns
        -------
        RunResult
            Same as run() — status, final_text, steps, budget.
        """
        enhanced = self._build_planned_task(task, plan, repo_map=repo_map,
                                            known_locations=known_locations)
        self._files_to_touch = getattr(plan, 'files_to_touch', None)
        return self.run(enhanced)

    @staticmethod
    def _build_planned_task(task: str, plan, repo_map: str = "",
                            known_locations: str = "") -> str:
        """Prepend the Planner's structured context to the raw task string.

        The resulting prompt tells the Coder what to fix, which files to touch,
        and in what order — while the original issue text is preserved below
        for full context.  When the plan includes a test_strategy, an explicit
        TEST-FIRST INSTRUCTIONS block is injected to trigger Red→Green TDD."""
        parts = [
            "A Planning agent has analyzed this issue and produced the following",
            "structured repair plan. Follow the plan steps in order. Only modify",
            "files listed in files_to_touch unless you discover the plan is",
            "incomplete — in that case, note the deviation in your final summary.",
            "",
            "=== REPAIR PLAN ===",
            f"Understanding: {getattr(plan, 'understanding', '')}",
            f"Root cause: {getattr(plan, 'root_cause_hypothesis', '')}",
            f"Files to touch: {', '.join(getattr(plan, 'files_to_touch', []))}",
            "Steps:",
        ]
        for i, step in enumerate(getattr(plan, 'plan_steps', []), 1):
            parts.append(f"  {i}. {step}")
        parts.append(f"Test strategy: {getattr(plan, 'test_strategy', '')}")

        # Inject explicit test-first instructions when a test_strategy exists.
        test_strategy = getattr(plan, 'test_strategy', '').strip()
        if test_strategy:
            parts.extend([
                "",
                "=== TEST-FIRST INSTRUCTIONS ===",
                "IMPORTANT: Follow the Red→Green workflow for this fix:",
                f"1. FIRST, write the test(s): {test_strategy}",
                "2. Run them — they MUST FAIL (this proves the test describes",
                "   behavior not yet implemented, whether it is a bug fix or a new feature).",
                "3. Then write the code fix / feature implementation.",
                "4. Run the tests again — they MUST PASS.",
                "5. In your final summary, include both the failing and passing test",
                "   outputs under these exact headings:",
                "   ### Red (before fix)",
                "   <paste failing test output>",
                "   ### Green (after fix)",
                "   <paste passing test output>",
            ])

        parts.extend([
            f"Risk notes: {getattr(plan, 'risk_notes', '')}",
        ])

        # Exact locations before the ranked map: the order the system prompt
        # tells the Coder to trust them in. The block carries its own header.
        if known_locations:
            parts.extend(["", known_locations])

        if repo_map:
            parts.extend([
                "",
                "=== REPOSITORY MAP (files ranked by structural relevance) ===",
                repo_map,
            ])

        parts.extend([
            "",
            "=== ORIGINAL ISSUE ===",
            task,
        ])
        return "\n".join(parts)

    @staticmethod
    def extract_test_evidence(final_text: str) -> dict:
        """Extract Red/Green test evidence from the Coder's final summary.

        The Coder is instructed to include '### Red (before fix)' and
        '### Green (after fix)' sections in its final summary.  This method
        extracts them for inclusion in the PR body.

        Returns
        -------
        dict
            {"red": "...", "green": "..."} with empty strings if not found.
        """
        evidence = {"red": "", "green": ""}
        if not final_text:
            return evidence

        # One pass over the headings, in the order they actually appear, so the
        # sections are delimited by their neighbours rather than by arithmetic
        # on marker lengths. The previous implementation subtracted a fixed
        # marker length from an offset that may have been found with a marker of
        # a different length, which could run backwards past the start of the
        # section — and it assumed Red always preceded Green.
        matches = [
            (m.start(), m.end(), m.group("kind").lower())
            for m in _EVIDENCE_HEADING_RE.finditer(final_text)
        ]
        if not matches:
            return evidence

        for i, (_, body_start, kind) in enumerate(matches):
            body_end = matches[i + 1][0] if i + 1 < len(matches) else len(final_text)
            section = final_text[body_start:body_end].strip()
            # Last heading of a kind wins, so a model that restates its results
            # reports the final state.
            if kind in evidence and section:
                evidence[kind] = _strip_code_fence(section)

        return evidence


# ═════════════════════════════════════════════════════════════════════════════
# Convenience + CLI
# ═════════════════════════════════════════════════════════════════════════════

def run(task: str, workspace: str | Path = ".", **kwargs) -> RunResult:
    """One-shot helper: build an agent and run a task."""
    return ReActAgent(workspace=workspace, **kwargs).run(task)


def _selftest() -> None:
    """Exercise the tools offline (no API key / no model call)."""
    import tempfile

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    with tempfile.TemporaryDirectory() as d:
        ws = Path(d).resolve()
        tools = default_tools(ws)

        def run_tool(name, **a):
            return tools[name][1](a)

        print("create:", run_tool("edit_file", path="pkg/calc.py",
                                   old_string="", new_string="def add(a, b):\n    return a + b\n"))
        print("list:  ", run_tool("list_dir", path=".").replace("\n", " "))
        print("read:  ", repr(run_tool("read_file", path="pkg/calc.py")[:40]))
        print("edit:  ", run_tool("edit_file", path="pkg/calc.py",
                                   old_string="a + b", new_string="a + b  # sum"))

        # path-traversal must be refused
        try:
            run_tool("read_file", path="../../etc/passwd")
            print("FAIL: traversal not blocked")
        except ToolError as e:
            print("guard: blocked traversal ->", e)

        # ambiguous edit must be rejected
        ws.joinpath("dup.py").write_text("x = 1\nx = 1\n", encoding="utf-8")
        try:
            run_tool("edit_file", path="dup.py", old_string="x = 1", new_string="x = 2")
            print("FAIL: ambiguous edit not caught")
        except ToolError as e:
            print("guard: ambiguous edit ->", e)

    print("\nself-test OK - tools work; set ANTHROPIC_API_KEY and pass a task to run for real.")


def _main(argv: list[str]) -> int:
    import argparse

    p = argparse.ArgumentParser(description="Run the autonomous SWE agent on a task.")
    p.add_argument("task", nargs="?", help="The task / issue text. Omit for an offline self-test.")
    p.add_argument("--workspace", default=".", help="Repo to work in (default: cwd).")
    p.add_argument("--auto-index", action="store_true", help="Index the repo before running.")
    p.add_argument("--sandbox", action="store_true",
                   help="Run tests inside a hardened Docker container (needs a running daemon).")
    p.add_argument("--sandbox-image", default=None, help="Override SANDBOX_IMAGE for this run.")
    # default=None so an unset flag falls through to Budget's .env-driven
    # defaults (MAX_STEPS / MAX_USD) instead of silently overriding them.
    p.add_argument("--max-steps", type=int, default=None,
                   help="Cap on model calls (default: MAX_STEPS env or 30).")
    p.add_argument("--max-usd", type=float, default=None,
                   help="Cap on USD spend (default: MAX_USD env or 5.0).")
    args = p.parse_args(argv)

    if not args.task:
        _selftest()
        return 0

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    # Optional hardened sandbox for test execution. Started once and reused for
    # the whole run — a container start costs a second or two, and a run may
    # call run_tests many times — then torn down in the finally.
    sandbox = None
    if args.sandbox:
        try:
            from .sandbox import Sandbox, SandboxError, docker_available
        except ImportError:
            from agent.sandbox import Sandbox, SandboxError, docker_available
        if not docker_available():
            print("error: --sandbox given but the Docker daemon is not reachable.", file=sys.stderr)
            return 1
        try:
            sandbox = Sandbox(args.workspace, image=args.sandbox_image)
            sandbox.start()
        except SandboxError as e:
            print(f"error: could not start sandbox: {e}", file=sys.stderr)
            return 1

    budget_overrides = {}
    if args.max_steps is not None:
        budget_overrides["max_steps"] = args.max_steps
    if args.max_usd is not None:
        budget_overrides["max_usd"] = args.max_usd

    try:
        result = run(
            args.task,
            workspace=args.workspace,
            auto_index=args.auto_index,
            budget=Budget(**budget_overrides),
            sandbox=sandbox,
        )
    except (ProviderError, ValueError) as e:
        # e.g. missing SDK / API key, or a bad workspace path
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        if sandbox is not None:
            sandbox.close()
    print("\n" + "=" * 70)
    print(result.summary())
    print("=" * 70)
    print(result.final_text)
    return 0 if result.status in ("completed", "max_tokens") else 1


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
