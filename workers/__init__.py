"""
workers — Celery application and task definitions.

This package defines the Celery app (the "worker brain") and the orchestrator
task that drives the full issue→PR pipeline. The app is configured from
environment variables, consistent with how agent/ bootstraps from .env. A
started worker also makes its processes non-dumpable (make_non_dumpable).

Start a worker:
    celery -A workers worker --loglevel=info

Enqueue a task programmatically:
    from workers.tasks import run_issue
    result = run_issue.delay("owner/repo", 42)
    print(result.get(timeout=300))
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

# Load .env so REDIS_URL, WORKSPACE_ROOT, etc. are visible.
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:
    pass

from celery import Celery
from celery.signals import worker_init, worker_process_init

log = logging.getLogger("workers")

# ── Celery app ───────────────────────────────────────────────────────────────

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

app = Celery("workers")

app.conf.update(
    # Broker (message queue) — Redis.
    broker_url=REDIS_URL, #receiver{inbox when main.py receives a webhook}

    # Result backend — same Redis, different DB so broker and results don't
    # collide. Swap /0 → /1 if the URL ends with a DB number.
    result_backend=REDIS_URL.rsplit("/", 1)[0] + "/1"
    if "/" in REDIS_URL.rsplit(":", 1)[-1] 
    else REDIS_URL + "/1", #sender{where the worker stores the results of the task it executed}

    # Serialization — JSON everywhere for debuggability and safety (no pickle).
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],

    # Timezone.
    timezone="UTC",
    enable_utc=True,

    # Reliability: acknowledge tasks AFTER they finish, not when they are
    # picked up. If a worker crashes mid-task, the message goes back to the
    # queue and another worker can retry it.
    task_acks_late=True,

    # Don't prefetch more than one task per worker slot — each run_issue is
    # heavy (clones a repo, calls an LLM many times) so we want even load
    # distribution across workers.
    worker_prefetch_multiplier=1,

    # Store results for 24 hours (enough to inspect a run, not forever).
    result_expires=86400,
)

# Auto-discover tasks in this package.
app.autodiscover_tasks(["workers"])


# ── Worker hardening: no reading the worker's secrets through /proc ──────────
# With the sandbox off, the repo's tests run in this container as the worker's
# own user. agent/loop.py gives them a scrubbed environment, but that only
# keeps the credentials out of the TEST process: the worker still holds every
# secret in its own environment, and any process of the same user can read
# /proc/<pid>/environ (and mem, maps, fd) of a dumpable process.
# prctl(PR_SET_DUMPABLE, 0) closes those to every process that lacks
# CAP_SYS_PTRACE (on recent kernels also CAP_SYS_ADMIN and CAP_PERFMON),
# which the worker's unprivileged user does, and stops core dumps of a
# process full of secrets.
#
# Defence in depth, not a boundary. It covers the worker's main process and
# the pool children forked from it. It does NOT protect secrets handed to
# other child processes: anything exec'd is dumpable again, so same-user code
# can read /proc/<pid>/environ of the children the worker starts. Those get a
# scrubbed copy of its environment (agent/envscrub.py): the host-side test
# runs (agent/loop.py), git (agent/github.py) and the docker CLI
# (agent/sandbox.py). Of them only git clone, ls-remote and push carry a
# secret, the GitHub token as an Authorization header in GIT_CONFIG_VALUE_n
# (agent/github.py, _auth_env), readable while they run. Docker starts the
# `celery inspect ping` healthcheck with the container's full environment,
# but in execute-only binaries, which the kernel makes non-dumpable, so it
# cannot be read there, and the probe they start gets a minimal environment
# (docker/worker.Dockerfile has the details and conditions). A `docker exec`
# shell gets that full environment too, unguarded. While the worker runs as
# a non-root user, the flag also keeps its own environ, mem and other
# owner-only /proc/self files from the worker itself (the kernel makes them
# root-owned). A worker running as root can still read them, and
# world-readable ones such as status and maps stay readable. The Coder's
# file tools refuse any file on the procfs at /proc in any case
# (agent/loop.py, _check_opened).
# Same-user code can also still read whatever files the worker can, reach
# Redis, Postgres and the network, and use any Docker daemon the worker can
# reach; that is why workers/tasks.py refuses runs without the sandbox while
# one is reachable, unless ALLOW_UNSANDBOXED_RUNS is set. In the worker image
# it cannot write to /app, which is root-owned and read-only for that user.
# The real boundary is not running repository code as this user at all:
# USE_SANDBOX=true.

_PR_SET_DUMPABLE = 4   # <linux/prctl.h>


def make_non_dumpable() -> bool:
    """prctl(PR_SET_DUMPABLE, 0) on the calling process. Linux only.

    Best-effort: returns True once the process is non-dumpable, False when
    that could not be done (not Linux, no libc, prctl refused). Never raises;
    a worker that cannot harden itself still starts, with a warning.
    """
    if not sys.platform.startswith("linux"):
        return False
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        prctl = libc.prctl
        prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4
        prctl.restype = ctypes.c_int
        if prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
    except Exception as e:
        log.warning("could not make the worker process non-dumpable: %s", e)
        return False
    return True


# Signals, not import time: `workers` is also imported by the API, by
# `celery inspect` and by the tests, none of which should change.
@worker_init.connect
def _harden_worker(**_kwargs) -> None:
    """The worker's main process, before the pool forks its children.

    Celery has not configured logging yet at this point, so a failure warning
    reaches stderr through Python's last-resort handler.
    """
    make_non_dumpable()


@worker_process_init.connect
def _harden_pool_process(**_kwargs) -> None:
    """Each pool child as it starts. A forked child has already inherited the
    flag; one the pool exec()s does not, and gets it here."""
    make_non_dumpable()
