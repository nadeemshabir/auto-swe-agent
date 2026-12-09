"""
tests/test_worker_hardening.py
The Celery worker makes itself non-dumpable, so test code running as the
worker's own user cannot read the worker's secrets from /proc/<pid>/environ.

The scrubbed environment in agent/loop.py only keeps credentials out of the
test process itself; its parent, the worker, still holds them, and a dumpable
process's environ is readable by every process of the same user.

Everything runs in subprocesses: dumpability is per process and cannot be
restored once dropped, so the pytest process itself is never touched. Only
dummy values are used, and the probes report what they found, never the bytes
they read.

Run:  pytest tests/test_worker_hardening.py -v
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="prctl() and /proc/<pid>/environ are Linux-only",
)

_PR_CAPBSET_DROP = 24

# Prints PR_GET_DUMPABLE (1 = dumpable) after importing everything that
# imports `workers` outside a running worker.
IMPORT_ONLY = """
import ctypes, json
import workers, workers.tasks, app.main
print(json.dumps({"dumpable": ctypes.CDLL(None).prctl(3, 0, 0, 0, 0)}))
"""

# Sends one Celery worker signal, the way a starting worker does.
SEND_SIGNAL = """
import ctypes, json, sys
import workers
from celery import signals
prctl = ctypes.CDLL(None).prctl
before = prctl(3, 0, 0, 0, 0)
getattr(signals, sys.argv[1]).send(sender=None)
print(json.dumps({"before": before, "after": prctl(3, 0, 0, 0, 0)}))
"""

# A stand-in worker: it holds a dummy secret in its environment, spawns a
# same-uid child that tries to read /proc/<its pid>/environ, calls the
# helper, and spawns the child again.
PARENT = r'''
import json, os, subprocess, sys

secret = sys.argv[1]
CHILD = """
import sys
try:
    with open("/proc/%s/environ" % sys.argv[1], "rb") as f:
        data = f.read()
except PermissionError:
    print("PermissionError")
except OSError as e:
    print(type(e).__name__)
else:
    print("read-secret" if sys.argv[2].encode() in data else "read-no-secret")
"""


def probe():
    proc = subprocess.run(
        [sys.executable, "-I", "-c", CHILD, str(os.getpid()), secret],
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        capture_output=True, text=True, timeout=60)
    return proc.stdout.strip() or "child failed: " + proc.stderr[-300:]


report = {}
with open("/proc/self/status") as f:
    report["cap_eff"] = int(next(l for l in f if l.startswith("CapEff:")).split()[1], 16)
report["before"] = probe()
try:
    from workers import make_non_dumpable
    report["hardened"] = make_non_dumpable()
except Exception as e:
    report["error"] = "%s: %s" % (type(e).__name__, e)
else:
    report["after"] = probe()
print(json.dumps(report))
'''


def _clean_env(**extra) -> dict:
    """No inherited variables: nothing real can reach the subprocesses."""
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONPATH": str(ROOT), **extra}


def _run(code: str, *args: str, env: dict | None = None, preexec_fn=None) -> dict:
    proc = subprocess.run(
        [sys.executable, "-c", code, *args], env=env or _clean_env(),
        capture_output=True, text=True, timeout=180, preexec_fn=preexec_fn)
    assert proc.returncode == 0, proc.stderr[-2000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _cap_eff() -> int:
    with open("/proc/self/status") as f:
        return int(next(l for l in f if l.startswith("CapEff:")).split()[1], 16)


def _drop_all_capabilities():
    """A preexec_fn that empties the capability bounding set before exec.

    Capabilities read any process's environ, dumpable or not: CAP_SYS_PTRACE,
    and on recent kernels CAP_SYS_ADMIN and CAP_PERFMON too. The worker runs
    as an unprivileged user with none, and so must the stand-in worker and
    its child (which inherits the bounding set) for the test to mean
    anything. They stay uid 0, so they can still read the interpreter and the
    project where only root can.
    """
    with open("/proc/sys/kernel/cap_last_cap") as f:
        last_cap = int(f.read())

    def preexec() -> None:
        prctl = ctypes.CDLL(None, use_errno=True).prctl
        prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4
        for cap in range(last_cap + 1):
            if prctl(_PR_CAPBSET_DROP, cap, 0, 0, 0) != 0:
                raise OSError(ctypes.get_errno(), f"PR_CAPBSET_DROP({cap})")

    return preexec


# ── importing `workers` changes nothing ──────────────────────────────────────

def test_importing_workers_does_not_change_dumpability():
    """The API, `celery inspect` and the tests import `workers` too."""
    assert _run(IMPORT_ONLY) == {"dumpable": 1}


# ── a starting worker hardens itself ─────────────────────────────────────────

@pytest.mark.parametrize("signal_name", ["worker_init", "worker_process_init"])
def test_worker_start_signals_make_the_process_non_dumpable(signal_name):
    """worker_init: the main process, before the prefork pool forks.
    worker_process_init: each pool child, including one the pool exec()s."""
    assert _run(SEND_SIGNAL, signal_name) == {"before": 1, "after": 0}


# ── what it buys: same-uid code cannot read the worker's environ ─────────────

def test_same_uid_child_cannot_read_a_non_dumpable_parents_environ():
    secret = f"dummy-worker-secret-{uuid.uuid4().hex}"
    preexec_fn = _drop_all_capabilities() if _cap_eff() else None
    try:
        report = _run(PARENT, secret,
                      env=_clean_env(AUTO_SWE_DUMMY_SECRET=secret),
                      preexec_fn=preexec_fn)
    except subprocess.SubprocessError as e:
        pytest.skip(f"cannot drop capabilities for the stand-in worker: {e}")

    if report["cap_eff"]:
        pytest.skip("the stand-in worker still has capabilities "
                    f"(CapEff={report['cap_eff']:#x}), which can read any "
                    "process's environ")
    if report["before"] != "read-secret":
        pytest.skip("this system already stops same-uid reads of "
                    f"/proc/<pid>/environ ({report['before']})")

    assert report.get("hardened") is True, report
    assert report["after"] == "PermissionError", report
