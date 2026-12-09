"""
tests/test_fs_confinement.py
What the Coder's file tools touch, and what a host-side test run leaves.

With the sandbox off, the repository's tests run on the worker as the
worker's own user, and a process they leave running can change the workspace
while the worker works on it. Even so:

  * read_file, edit_file (its read, its rewrite and its create) and
    search_code act only on the file they checked. A directory swapped for a
    symlink between the check and the open must not redirect them, to a file
    outside the workspace or to /proc/self, whose environ holds every secret
    of the worker, not even through another mount namespace, where the
    kernel reports a path inside the workspace for /proc files; a FIFO
    swapped in must not block them. The race is made deterministic by doing
    the swap right before the tool's open (a hook on os.open, io.open and
    open), and is also run against a real racing process.
  * localization lists a traceback path only if it names a plain file inside
    the workspace, and its identifier grep reads only such files.
  * a host-side test run (the run_tests tool, run_test_suite) runs in its own
    session, and its whole process group is killed when it ends: normally,
    by its timeout, or by an exception. A background process that holds its
    output pipes does not stall it.

Offline; every secret is a dummy string. The parts that need Linux (/proc,
renameat2, user and mount namespaces) are skipped elsewhere, and where such
namespaces cannot be made.
"""

from __future__ import annotations

import builtins
import contextlib
import ctypes
import io
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

import agent.localize as localize_mod
import agent.loop as loop_mod
from agent.loop import ToolError, default_tools, run_test_suite

OUTSIDE_SECRET = "dummy-ghp-OUTSIDE-0001"

linux_only = pytest.mark.skipif(not os.path.isdir("/proc/self/fd"),
                                reason="needs /proc/self/fd (Linux)")
needs_fifo = pytest.mark.skipif(not hasattr(os, "mkfifo") or not hasattr(signal, "setitimer"),
                                reason="needs POSIX FIFOs and interval timers")


# ── helpers ──────────────────────────────────────────────────────────────────

class _SwapBeforeOpen:
    """Stands in for a process racing a tool: the `nth` open of a path at or
    under `watch` first runs `swap`, after every check the tool made on the
    path and before the open itself. It hooks os.open, io.open (pathlib's
    read_bytes and write_bytes) and the open builtin, so it does not depend
    on how the tool opens the file."""

    def __init__(self, monkeypatch, watch: Path, swap, nth: int = 1):
        self.swapped = False
        watched = str(watch)
        seen = 0
        real_os_open, real_io_open = os.open, io.open

        def before(path):
            nonlocal seen
            if self.swapped or isinstance(path, int):
                return
            p = os.fsdecode(os.fspath(path))
            if p == watched or p.startswith(watched + os.sep):
                seen += 1
                if seen == nth:
                    self.swapped = True
                    swap()

        def os_open(path, *args, **kwargs):
            before(path)
            return real_os_open(path, *args, **kwargs)

        def io_open(file, *args, **kwargs):
            before(file)
            return real_io_open(file, *args, **kwargs)

        monkeypatch.setattr(os, "open", os_open)
        monkeypatch.setattr(io, "open", io_open)
        monkeypatch.setattr(builtins, "open", io_open)


def _swap_dir_for_link(ws: Path, name: str, target):
    """Move the directory ws/name away and put a symlink to `target` there."""
    def swap():
        os.rename(ws / name, ws / f"{name}.moved")
        os.symlink(target, ws / name)
    return swap


def _swap_for_fifo(path: Path):
    def swap():
        path.unlink()
        os.mkfifo(path)
    return swap


class _Blocked(BaseException):
    """A host-side open blocked. A BaseException, so that code which catches
    every Exception (localization does) cannot hide it."""


@contextlib.contextmanager
def _deadline(seconds: float = 3.0):
    """Fail instead of hanging the suite when the body blocks, as opening a
    FIFO does until the other end is opened."""
    def ring(signum, frame):
        raise _Blocked(f"blocked for {seconds}s (opened a FIFO?)")

    previous = signal.signal(signal.SIGALRM, ring)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


# ═════════════════════════════════════════════════════════════════════════════
# The file tools act only on the file they checked
# ═════════════════════════════════════════════════════════════════════════════

@pytest.fixture
def swap_ws(tmp_path):
    """ws/d holds the files the tools are asked about; outside/ holds files
    of the same names, one with a dummy secret, that a swapped-in symlink to
    it would expose."""
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    (outside / "secret.txt").write_text(f"TOKEN = '{OUTSIDE_SECRET}'\n")
    ws = tmp_path / "ws"
    (ws / "d" / "sub").mkdir(parents=True)
    (ws / "d" / "secret.txt").write_text("TOKEN = 'placeholder'\n")
    (ws / "d" / "status").write_text("harmless\n")
    (ws / "app.py").write_text("def paginate(n):\n    return n\n")
    return ws.resolve(), outside.resolve()


@linux_only
@pytest.mark.parametrize("link_to", ["outside", "proc-self"])
def test_read_file_reads_only_the_file_it_checked(swap_ws, monkeypatch, link_to):
    """Right after the checks, d becomes a symlink to /proc/self (read here
    for its status file, which holds no secret; its environ holds every
    secret of the worker), or to a directory outside the workspace."""
    ws, outside = swap_ws
    target, name = (outside, "secret.txt") if link_to == "outside" else ("/proc/self", "status")
    read = default_tools(ws, retrieval=False)["read_file"][1]
    hook = _SwapBeforeOpen(monkeypatch, ws / "d", _swap_dir_for_link(ws, "d", target))
    with pytest.raises(ToolError, match="changed while it was being read"):
        read({"path": f"d/{name}"})
    assert hook.swapped


@linux_only
@pytest.mark.parametrize("nth, doing", [(1, "read"), (2, "written")],
                         ids=["swapped-before-the-read", "swapped-before-the-write"])
def test_edit_file_rewrites_only_the_file_it_checked(swap_ws, monkeypatch, nth, doing):
    ws, outside = swap_ws
    inside_before = (ws / "d" / "secret.txt").read_bytes()
    outside_before = (outside / "secret.txt").read_bytes()
    edit = default_tools(ws, retrieval=False)["edit_file"][1]
    hook = _SwapBeforeOpen(monkeypatch, ws / "d", _swap_dir_for_link(ws, "d", outside), nth=nth)
    with pytest.raises(ToolError, match=f"changed while it was being {doing}"):
        edit({"path": "d/secret.txt", "old_string": "TOKEN", "new_string": "CHANGED"})
    assert hook.swapped
    assert (outside / "secret.txt").read_bytes() == outside_before   # not even truncated
    assert (ws / "d.moved" / "secret.txt").read_bytes() == inside_before


@linux_only
@pytest.mark.parametrize("path", ["d/new.py", "d/sub/new.py"])
def test_edit_file_creates_only_in_the_directory_it_checked(swap_ws, monkeypatch, path):
    ws, outside = swap_ws
    edit = default_tools(ws, retrieval=False)["edit_file"][1]
    hook = _SwapBeforeOpen(monkeypatch, ws / "d", _swap_dir_for_link(ws, "d", outside))
    with pytest.raises(ToolError, match="changed while it was being created"):
        edit({"path": path, "old_string": "", "new_string": "x = 1\n"})
    assert hook.swapped
    assert sorted(p.relative_to(outside).as_posix() for p in outside.rglob("*")) == \
        ["secret.txt", "sub"]


@linux_only
def test_search_code_reads_only_the_files_it_checked(swap_ws, monkeypatch):
    ws, outside = swap_ws
    search = default_tools(ws, retrieval=False)["search_code"][1]
    hook = _SwapBeforeOpen(monkeypatch, ws / "d" / "secret.txt",
                           _swap_dir_for_link(ws, "d", outside))
    out = search({"pattern": "TOKEN|paginate"})
    assert hook.swapped
    assert OUTSIDE_SECRET not in out
    assert out == "app.py:1: def paginate(n):"


def _renameat2():
    try:
        return ctypes.CDLL(None, use_errno=True).renameat2
    except (OSError, AttributeError):
        return None


_FLIP = """
import ctypes, time
libc = ctypes.CDLL(None, use_errno=True)
end = time.time() + 30
while time.time() < end:
    libc.renameat2(-100, b"d", -100, b"d_lnk", 2)      # AT_FDCWD, RENAME_EXCHANGE
"""


@linux_only
@pytest.mark.skipif(_renameat2() is None, reason="needs renameat2 (glibc 2.28 or newer)")
def test_read_file_never_reads_through_a_racing_swap(tmp_path):
    """The race itself: a separate process keeps exchanging the directory d
    with a symlink to a directory outside the workspace (atomically, with
    renameat2) while read_file is called in a loop. Before the opened file
    was checked, about a quarter of the calls returned the outside file."""
    ws = tmp_path / "ws"
    (ws / "d").mkdir(parents=True)
    (ws / "d" / "secret.txt").write_text("harmless\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text(f"{OUTSIDE_SECRET}\n")
    os.symlink(outside, ws / "d_lnk")
    read = default_tools(ws.resolve(), retrieval=False)["read_file"][1]
    counts = {"harmless": 0, "leaked": 0, "refused": 0, "other": 0}
    flipper = subprocess.Popen([sys.executable, "-I", "-c", _FLIP], cwd=ws,
                               env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")})
    try:
        time.sleep(0.2)
        for _ in range(600):
            try:
                out = read({"path": "d/secret.txt"})
            except ToolError:
                counts["refused"] += 1      # escapes the workspace, or changed
                continue
            except Exception:                # e.g. pathlib losing the race itself
                counts["other"] += 1
                continue
            counts["leaked" if OUTSIDE_SECRET in out else "harmless"] += 1
    finally:
        flipper.kill()
        flipper.wait()
    assert counts["leaked"] == 0, counts
    assert counts["refused"] > 0, f"the swap never raced the reads: {counts}"


@linux_only
def test_a_workspace_that_resolves_into_proc_is_never_read():
    """A workspace directory replaced by a symlink to /proc/self before the
    tools were built resolves to /proc/<pid>, and every path in it then
    passes the path checks. Nothing in /proc is read even so."""
    tools = default_tools(Path("/proc/self").resolve(), retrieval=False)
    with pytest.raises(ToolError, match="is in /proc"):
        tools["read_file"][1]({"path": "status"})
    assert tools["search_code"][1]({"pattern": "Name", "path": "status"}) == "(no matches)"


@contextlib.contextmanager
def _procfs_bound_elsewhere(ws: Path):
    """Stands in for code that ran in the workspace and made user and mount
    namespaces of its own (no privilege is needed where user namespaces are
    allowed), with procfs bound at ws/m in them; the worker's ws/m stays
    empty. Yields the path through which the worker reaches its own
    /proc/self there. The kernel reports a file opened that way by its path
    in that namespace, ws/m/<pid>/..., which is inside the workspace. Skips
    the test where such namespaces cannot be made (no unshare, user
    namespaces disabled, or refused by a seccomp profile such as Docker's
    default)."""
    if shutil.which("unshare") is None:
        pytest.skip("needs unshare (util-linux)")
    (ws / "m").mkdir()
    holder = subprocess.Popen(
        ["unshare", "-Urm", "--propagation", "private", "sh", "-c",
         'mount --rbind /proc "$1" && echo ready && exec sleep 60', "sh", str(ws / "m")],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")})
    try:
        if holder.stdout.readline().strip() != "ready":
            pytest.skip("cannot bind procfs in user and mount namespaces of its own here")
        yield f"/proc/{holder.pid}/root{ws}/m/self"
    finally:
        holder.kill()
        holder.wait()
        holder.stdout.close()


@linux_only
@pytest.mark.parametrize("tool", ["read_file", "edit_file"])
def test_procfs_bound_inside_the_workspace_elsewhere_is_never_opened(swap_ws, monkeypatch, tool):
    """Right after the checks, d becomes a symlink into another mount
    namespace, to the worker's own /proc/self there (read here for its
    status file, which holds no secret; its environ holds every secret of
    the worker). Every path check passes on the path the kernel reports,
    ws/m/<pid>/status; only the opened file's device shows it is on procfs."""
    ws, _ = swap_ws
    args = {"path": "d/status"}
    if tool == "edit_file":
        args.update(old_string="harmless", new_string="changed")
    with _procfs_bound_elsewhere(ws) as own_proc:
        handler = default_tools(ws, retrieval=False)[tool][1]
        hook = _SwapBeforeOpen(monkeypatch, ws / "d" / "status",
                               _swap_dir_for_link(ws, "d", own_proc))
        with pytest.raises(ToolError, match="is in /proc"):
            handler(args)
        assert hook.swapped


@linux_only
def test_search_and_localization_skip_procfs_bound_inside_the_workspace_elsewhere(
        swap_ws, monkeypatch):
    ws, _ = swap_ws
    with _procfs_bound_elsewhere(ws) as own_proc:
        search = default_tools(ws, retrieval=False)["search_code"][1]
        hook = _SwapBeforeOpen(monkeypatch, ws / "d" / "status",
                               _swap_dir_for_link(ws, "d", own_proc))
        assert search({"pattern": "^Name:|paginate"}) == "app.py:1: def paginate(n):"
        assert hook.swapped
        # Localization's checked read, on the same path (d is the symlink now).
        assert localize_mod._read_checked(ws / "d" / "status", ws) is None


@linux_only
def test_procfs_is_recognised_by_its_device_whatever_path_is_reported(swap_ws, monkeypatch):
    """The tests above, for where such namespaces cannot be made: d becomes
    a symlink to /proc/self, and the path the kernel reports for an opened
    file in /proc is rewritten to the one it reports through another mount
    namespace with procfs bound at ws/m."""
    ws, _ = swap_ws
    real_readlink = os.readlink

    def as_reported_elsewhere(path, *args, **kwargs):
        target = real_readlink(path, *args, **kwargs)
        if (isinstance(target, str) and target.startswith("/proc/")
                and os.fsdecode(os.fspath(path)).startswith("/proc/self/fd/")):
            return str(ws / "m") + target[len("/proc"):]
        return target

    monkeypatch.setattr(os, "readlink", as_reported_elsewhere)
    read = default_tools(ws, retrieval=False)["read_file"][1]
    hook = _SwapBeforeOpen(monkeypatch, ws / "d", _swap_dir_for_link(ws, "d", "/proc/self"))
    with pytest.raises(ToolError, match="is in /proc"):
        read({"path": "d/status"})
    assert hook.swapped
    assert localize_mod._read_checked(ws / "d" / "status", ws) is None


@needs_fifo
@pytest.mark.parametrize("tool, nth, message", [
    ("read_file", 1, "changed while it was being read"),
    ("edit_file", 1, "changed while it was being read"),
    ("edit_file", 2, "changed while it was being written"),
], ids=["read_file", "edit_file-read", "edit_file-write"])
def test_a_fifo_swapped_in_after_the_checks_does_not_block(tmp_path, monkeypatch,
                                                            tool, nth, message):
    """The tools refuse a FIFO they find at the path, but one swapped in after
    that check used to block the open for good (nothing writes to it, or
    reads from it, while the sandbox is paused)."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "data.txt").write_text("a\n")
    ws = ws.resolve()
    args = {"path": "data.txt"}
    if tool == "edit_file":
        args.update(old_string="a", new_string="b")
    handler = default_tools(ws, retrieval=False)[tool][1]
    hook = _SwapBeforeOpen(monkeypatch, ws / "data.txt", _swap_for_fifo(ws / "data.txt"), nth=nth)
    with _deadline():
        with pytest.raises(ToolError, match=message):
            handler(args)
    assert hook.swapped


@needs_fifo
def test_search_code_skips_a_fifo_swapped_in_after_the_checks(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "app.py").write_text("def paginate(n):\n    return n\n")
    (ws / "data.txt").write_text("needle\n")
    ws = ws.resolve()
    search = default_tools(ws, retrieval=False)["search_code"][1]
    hook = _SwapBeforeOpen(monkeypatch, ws / "data.txt", _swap_for_fifo(ws / "data.txt"))
    with _deadline():
        out = search({"pattern": "paginate|needle"})
    assert hook.swapped
    assert out == "app.py:1: def paginate(n):"


# ── how the tools behave otherwise: as before ────────────────────────────────

@pytest.fixture
def plain_ws(tmp_path):
    ws = tmp_path / "ws"
    (ws / "pkg").mkdir(parents=True)
    (ws / "pkg" / "calc.py").write_bytes(b"def add(a, b):\r\n    return a + b\r\n")
    (ws / "documentation").mkdir()
    os.symlink("documentation", ws / "docs")       # symlinks inside the workspace
    os.symlink("pkg/calc.py", ws / "alias.py")
    return ws.resolve()


CALC = "def add(a, b):\n    return a + b\n"


def test_read_file_reads_as_before(plain_ws):
    read = default_tools(plain_ws, retrieval=False)["read_file"][1]
    assert read({"path": "pkg/calc.py"}) == CALC                 # CRLF shown as LF
    assert read({"path": str(plain_ws / "pkg" / "calc.py")}) == CALC
    assert read({"path": "./pkg/../pkg/calc.py"}) == CALC
    # A symlink inside the workspace reads the file it points to.
    assert read({"path": "alias.py"}) == CALC
    with pytest.raises(ToolError, match="file not found: nope.py"):
        read({"path": "nope.py"})
    with pytest.raises(ToolError, match="not a file: pkg"):
        read({"path": "pkg"})


def test_edit_file_rewrites_in_place_as_before(plain_ws):
    edit = default_tools(plain_ws, retrieval=False)["edit_file"][1]
    calc = plain_ws / "pkg" / "calc.py"
    calc.chmod(0o755)
    inode = calc.stat().st_ino
    assert edit({"path": "pkg/calc.py", "old_string": "a + b",
                 "new_string": "a + b  # sum"}) == "edited pkg/calc.py (1 replacement)"
    assert calc.read_bytes() == b"def add(a, b):\n    return a + b  # sum\n"
    st = calc.stat()
    assert st.st_ino == inode and stat.S_IMODE(st.st_mode) == 0o755
    with pytest.raises(ToolError, match="old_string not found"):
        edit({"path": "pkg/calc.py", "old_string": "a - b", "new_string": "x"})
    assert calc.read_bytes() == b"def add(a, b):\n    return a + b  # sum\n"


def test_edit_file_through_a_symlink_inside_the_workspace_edits_its_target(plain_ws):
    edit = default_tools(plain_ws, retrieval=False)["edit_file"][1]
    assert edit({"path": "alias.py", "old_string": "a + b",
                 "new_string": "b + a"}) == "edited alias.py (1 replacement)"
    assert (plain_ws / "alias.py").is_symlink()
    assert (plain_ws / "pkg" / "calc.py").read_text() == "def add(a, b):\n    return b + a\n"


def test_edit_file_creates_as_before(plain_ws):
    edit = default_tools(plain_ws, retrieval=False)["edit_file"][1]
    assert edit({"path": "new/deep/mod.py", "old_string": "",
                 "new_string": "x = 1\n"}) == "created new/deep/mod.py (6 bytes)"
    created = plain_ws / "new" / "deep" / "mod.py"
    assert created.read_bytes() == b"x = 1\n"
    reference = plain_ws / "reference.txt"
    reference.write_text("")                       # what any new file gets
    assert stat.S_IMODE(created.stat().st_mode) == stat.S_IMODE(reference.stat().st_mode)
    assert edit({"path": "top.py", "old_string": "", "new_string": ""}) == "created top.py (0 bytes)"
    # Through a directory symlink inside the workspace: lands in its target.
    assert edit({"path": "docs/guide.md", "old_string": "",
                 "new_string": "# Guide\n"}) == "created docs/guide.md (8 bytes)"
    assert (plain_ws / "documentation" / "guide.md").read_text() == "# Guide\n"
    with pytest.raises(ToolError, match="pkg/calc.py already exists"):
        edit({"path": "pkg/calc.py", "old_string": "", "new_string": "x"})
    with pytest.raises(ToolError, match="could not create pkg/calc.py/x.py"):
        edit({"path": "pkg/calc.py/x.py", "old_string": "", "new_string": "x"})


def test_search_code_searches_as_before(plain_ws):
    search = default_tools(plain_ws, retrieval=False)["search_code"][1]
    assert search({"pattern": "def add"}) == "pkg/calc.py:1: def add(a, b):"   # not via alias.py
    assert search({"pattern": "return", "path": "pkg/calc.py"}) == "pkg/calc.py:2: return a + b"
    assert search({"pattern": "absent"}) == "(no matches)"


# ═════════════════════════════════════════════════════════════════════════════
# Localization lists and reads only files inside the workspace
# ═════════════════════════════════════════════════════════════════════════════

@pytest.fixture
def loc_ws(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "mod.py").write_text("def f():\n    pass\n")
    (tmp_path / "exists.txt").write_text("x\n")            # next to the workspace
    ws = tmp_path / "ws"
    (ws / "pkg").mkdir(parents=True)
    (ws / "pkg" / "mod.py").write_text("def f():\n    pass\n")
    os.symlink(outside / "mod.py", ws / "link.py")
    os.symlink(outside, ws / "ext")
    (ws / ".git").mkdir()
    (ws / ".git" / "config").write_text("[core]\n")
    return ws.resolve()


@pytest.mark.parametrize("frame", [
    'File "/../exists.txt", line 1, in <module>',     # a '..' out of the workspace
    'File "../exists.txt", line 1',
    'File "../outside/mod.py", line 2, in f',
    'File "link.py", line 1, in f',                    # a symlink to a file outside
    'File "ext/mod.py", line 2, in f',                 # through a directory symlink out
    'File ".git/config", line 1',                      # git metadata
])
def test_traceback_paths_outside_the_workspace_are_not_listed(loc_ws, frame):
    issue = f"Traceback (most recent call last):\n  {frame}\nValueError: boom\n"
    assert localize_mod.extract_locations(issue, loc_ws) == ""


@pytest.mark.skipif(not os.path.isfile("/etc/passwd"), reason="needs /etc/passwd")
def test_an_absolute_traceback_path_is_never_taken_as_is(loc_ws):
    """Up to four trailing components of a traceback path are tried; for a
    short absolute path that used to include its leading '/', so a file
    anywhere on the worker was listed."""
    assert localize_mod.extract_locations('File "/etc/passwd", line 1', loc_ws) == ""


def test_traceback_paths_inside_the_workspace_are_still_listed(loc_ws):
    out = localize_mod.extract_locations(
        'Traceback:\n  File "/home/reporter/proj/pkg/mod.py", line 2, in f\n'
        '  File "a\x00b.py", line 1\n', loc_ws)
    assert "- pkg/mod.py:2 (in f) — from the issue's traceback" in out


@linux_only
def test_localization_reads_only_files_inside_the_workspace(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "mod.py").write_text("def zz_outside_only_fn():\n    return 1\n")
    ws = tmp_path / "ws"
    (ws / "pkg").mkdir(parents=True)
    (ws / "pkg" / "mod.py").write_text("x = 1\n")
    ws = ws.resolve()
    hook = _SwapBeforeOpen(monkeypatch, ws / "pkg", _swap_dir_for_link(ws, "pkg", outside))
    out = localize_mod.extract_locations("`zz_outside_only_fn` is wrong", ws)
    assert hook.swapped
    assert out == ""


@needs_fifo
def test_localization_skips_a_fifo_swapped_in_after_the_walk(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "app.py").write_text("def paginate(n):\n    return n\n")
    (ws / "other.py").write_text("def paginate(n):\n    return n\n")
    ws = ws.resolve()
    hook = _SwapBeforeOpen(monkeypatch, ws / "other.py", _swap_for_fifo(ws / "other.py"))
    with _deadline():
        out = localize_mod.extract_locations("`paginate` is wrong", ws)
    assert hook.swapped
    assert "app.py:1" in out and "other.py" not in out


# ═════════════════════════════════════════════════════════════════════════════
# A host-side test run leaves no process behind
# ═════════════════════════════════════════════════════════════════════════════

_SUITE = '''
import os, subprocess, sys, time
from pathlib import Path


def test_leaves_a_process_behind():
    assert "GITHUB_TOKEN" not in os.environ        # the scrubbed environment
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "@MARKER@"]@REDIRECT@)
    Path("@PIDFILE@").write_text(str(child.pid))
    time.sleep(@HANG@)
'''


@pytest.fixture
def marker():
    """A unique string in the command line of every process a test starts
    (the background process's argv, and the workspace path pytest gets), so
    the test can tell whether any is still running, and kill it afterwards
    whatever the outcome."""
    token = f"fs-confinement-{uuid.uuid4().hex}"
    yield token
    for pid in _running(token):
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def _running(token: str) -> list[int]:
    """Live processes whose command line contains `token` (a zombie's is empty)."""
    pids = []
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            with contextlib.suppress(OSError):
                if token.encode() in Path(f"/proc/{entry}/cmdline").read_bytes():
                    pids.append(int(entry))
    return pids


def _all_gone(token: str, within: float = 5.0) -> bool:
    deadline = time.monotonic() + within
    while _running(token):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


def _suite(tmp_path: Path, token: str, *, holds_pipes: bool, hang: float = 0,
           own_session: bool = False) -> tuple[Path, Path]:
    """A workspace whose one test starts a background process, records its
    pid and then sleeps `hang` seconds. With holds_pipes, pytest captures
    nothing (-s), so the process inherits pytest's own stdout and stderr: the
    pipes the run reads. With own_session, the process leaves pytest's
    session (setsid)."""
    ws = tmp_path / token
    ws.mkdir()
    pidfile = tmp_path / "background.pid"
    redirect = ("" if holds_pipes else
                ", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL")
    if own_session:
        redirect += ", start_new_session=True"
    (ws / "test_background.py").write_text(
        _SUITE.replace("@MARKER@", token).replace("@REDIRECT@", redirect)
        .replace("@PIDFILE@", str(pidfile)).replace("@HANG@", repr(hang)))
    if holds_pipes:
        (ws / "pytest.ini").write_text("[pytest]\naddopts = -s\n")
    return ws.resolve(), pidfile


def _run(entry: str, ws: Path, timeout: int, monkeypatch) -> tuple[int, str]:
    """Run the suite through the run_tests tool or run_test_suite; the exit
    code and output either way."""
    if entry == "run_test_suite":
        return run_test_suite(ws, timeout=timeout)
    monkeypatch.setattr(loop_mod, "RUN_TESTS_TIMEOUT", timeout)
    first, _, rest = default_tools(ws, retrieval=False)["run_tests"][1]({}).partition("\n")
    assert first.startswith("exit code: ")
    return int(first.removeprefix("exit code: ")), rest


@linux_only
@pytest.mark.parametrize("holds_pipes", [False, True], ids=["own-output", "holds-the-pipes"])
@pytest.mark.parametrize("entry", ["run_tests", "run_test_suite"])
def test_a_host_run_leaves_no_process_behind(tmp_path, marker, monkeypatch, entry, holds_pipes):
    """Before, the background process outlived the run; and one that held the
    output pipes made the run wait for it until the timeout, which then
    reported a suite that had passed as timed out."""
    monkeypatch.setenv("GITHUB_TOKEN", "dummy-ghp-HOSTRUN-0001")
    ws, pidfile = _suite(tmp_path, marker, holds_pipes=holds_pipes)
    started = time.monotonic()
    code, out = _run(entry, ws, 15, monkeypatch)
    elapsed = time.monotonic() - started
    assert pidfile.exists(), "the suite never started its background process"
    assert _all_gone(marker), "a process the suite started outlived the run"
    assert (code, "1 passed" in out) == (0, True), out
    assert elapsed < 10, f"the run took {elapsed:.1f}s: it waited for the background process"


@linux_only
@pytest.mark.parametrize("entry", ["run_tests", "run_test_suite"])
def test_a_host_run_that_times_out_leaves_no_process_behind(tmp_path, marker, monkeypatch, entry):
    """Before, the timeout killed pytest itself but not what it had started."""
    ws, pidfile = _suite(tmp_path, marker, holds_pipes=False, hang=60)
    started = time.monotonic()
    if entry == "run_test_suite":
        assert run_test_suite(ws, timeout=3) == (-1, "verification run timed out after 3s")
    else:
        with pytest.raises(ToolError, match=r"^tests timed out after 3s$"):
            _run(entry, ws, 3, monkeypatch)
    assert time.monotonic() - started < 10
    assert pidfile.exists(), "the suite never started its background process"
    assert _all_gone(marker), "a process the suite started outlived the timed-out run"


@linux_only
def test_a_host_run_ended_by_an_exception_leaves_no_process_behind(tmp_path, marker, monkeypatch):
    """An exception while the run is waiting, such as Celery's soft time
    limit, kills the whole group on its way out."""
    ws, pidfile = _suite(tmp_path, marker, holds_pipes=False, hang=60)

    class Interrupted(Exception):
        pass

    def interrupted(self, *args, **kwargs):
        deadline = time.monotonic() + 20
        while not pidfile.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        raise Interrupted("e.g. the soft time limit")

    monkeypatch.setattr(subprocess.Popen, "communicate", interrupted)
    with pytest.raises(Interrupted):
        run_test_suite(ws, timeout=30)
    assert pidfile.exists(), "the suite never started its background process"
    assert _all_gone(marker), "a process the suite started outlived the interrupted run"


@linux_only
def test_a_process_that_left_the_session_cannot_stall_the_run(tmp_path, marker, monkeypatch):
    """The limit of the group kill: a process that moved to a process group
    of its own (here with setsid, as a daemon does) is not killed with the
    group, and survives the run. While it holds the output pipes, the run
    still returns HOST_TESTS_DRAIN_S after pytest exited, with pytest's
    output; before, it waited for the timeout and reported the suite as
    timed out."""
    monkeypatch.setattr(loop_mod, "HOST_TESTS_DRAIN_S", 1.0, raising=False)
    ws, pidfile = _suite(tmp_path, marker, holds_pipes=True, own_session=True)
    started = time.monotonic()
    code, out = run_test_suite(ws, timeout=15)
    elapsed = time.monotonic() - started
    assert pidfile.exists(), "the suite never started its background process"
    assert (code, "1 passed" in out) == (0, True), out
    assert elapsed < 8, f"the run took {elapsed:.1f}s"


@pytest.mark.parametrize("entry", ["run_tests", "run_test_suite"])
def test_a_host_run_reports_output_that_is_not_utf8(tmp_path, monkeypatch, entry):
    """A byte that is not UTF-8 in the output used to raise UnicodeDecodeError
    out of both (run_test_suite promises never to raise); it is replaced."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "test_bytes.py").write_text(
        "import os\n\ndef test_prints_latin1():\n    os.write(1, b'caf\\xe9\\n')\n")
    (ws / "pytest.ini").write_text("[pytest]\naddopts = -s\n")
    code, out = _run(entry, ws.resolve(), 60, monkeypatch)
    assert code == 0 and "caf\ufffd" in out, out
