"""
tests/test_api_sandbox_optout.py
POST /runs cannot switch the sandbox off while USE_SANDBOX is on.

The sandbox needs the worker to reach the host's Docker daemon, which is root
on the host (under docker-compose, DOCKER_GID adds the socket's group to every
process in the worker). A run with use_sandbox=false executes the
repository's tests in the worker itself, so before this guard one
authenticated request, or a leaked AGENT_API_TOKEN, could turn the sandbox off
and run repository-controlled code next to the socket. Now an explicit
opt-out under USE_SANDBOX is refused with 400; it goes through only when the
operator sets ALLOW_UNSANDBOXED_RUNS. Any other request gets USE_SANDBOX or
the body's opt-in.

FastAPI's TestClient drives the real app. Settings are patched on the module,
run_issue.apply_async is replaced by a recorder (nothing reaches Redis), the
audit row goes to in-memory SQLite, and the token is a dummy. No network.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent

TOKEN = "dummy-agent-token-0001"
AUTH = {"X-Agent-Token": TOKEN}
BODY = {"repo": "octo/test", "issue_number": 7}


@pytest.fixture
def api(monkeypatch):
    from starlette.testclient import TestClient

    import app.main as am
    import workers.tasks as wt
    from db.session import (_get_engine, _get_session_factory, init_db,
                            reset_singletons)

    reset_singletons()
    _get_engine("sqlite:///:memory:")
    _get_session_factory("sqlite:///:memory:")
    init_db()

    # Pin every setting the endpoint reads, so the ambient .env cannot change
    # the outcome. raising=False for the opt-in: without the flag, these tests
    # fail on the behaviour; its name is pinned by the environment test below.
    monkeypatch.setattr(am, "AGENT_API_TOKEN", TOKEN)
    monkeypatch.setattr(am, "AGENT_REPO_ALLOWLIST", set())
    monkeypatch.setattr(am, "RUNS_RATE_LIMIT", 1000)
    monkeypatch.setattr(am, "RUNS_RATE_WINDOW_S", 60)
    monkeypatch.setattr(am, "_rate_buckets", {})
    monkeypatch.setattr(am, "USE_SANDBOX", False)
    monkeypatch.setattr(am, "ALLOW_UNSANDBOXED_RUNS", False, raising=False)

    enqueued: list[dict] = []

    class FakeAsyncResult:
        def __init__(self, task_id):
            self.id = task_id

    def fake_apply_async(args=None, kwargs=None, task_id=None, **rest):
        enqueued.append({"args": args, "kwargs": kwargs, "task_id": task_id})
        return FakeAsyncResult(task_id)

    monkeypatch.setattr(wt.run_issue, "apply_async", fake_apply_async)
    client = TestClient(am.app)

    def configure(*, use_sandbox: bool, allow: bool) -> None:
        monkeypatch.setattr(am, "USE_SANDBOX", use_sandbox)
        monkeypatch.setattr(am, "ALLOW_UNSANDBOXED_RUNS", allow, raising=False)

    def post(extra: dict | None = None, headers: dict | None = AUTH):
        return client.post("/runs", json={**BODY, **(extra or {})}, headers=headers)

    def manual_events() -> list:
        from db.models import WebhookEvent
        with _get_session_factory()() as s:
            return s.query(WebhookEvent).filter_by(event_type="manual").all()

    yield SimpleNamespace(configure=configure, post=post, enqueued=enqueued,
                          manual_events=manual_events)
    reset_singletons()


# (USE_SANDBOX, ALLOW_UNSANDBOXED_RUNS, extra body, the run's use_sandbox)
ACCEPTED = [
    (False, False, {}, False),
    (False, False, {"use_sandbox": None}, False),
    (False, False, {"use_sandbox": True}, True),     # smoke-testing the sandbox
    (False, False, {"use_sandbox": False}, False),   # same as the default
    (True, False, {}, True),
    (True, False, {"use_sandbox": None}, True),
    (True, False, {"use_sandbox": True}, True),
    (True, True, {}, True),
    (True, True, {"use_sandbox": True}, True),
    (True, True, {"use_sandbox": False}, False),     # the operator's opt-in
    (False, True, {}, False),
    (False, True, {"use_sandbox": False}, False),
]


@pytest.mark.parametrize(
    "use_sandbox, allow, extra, expected", ACCEPTED,
    ids=[f"USE_SANDBOX={u}-ALLOW={a}-body={e.get('use_sandbox', 'absent')}"
         for u, a, e, _ in ACCEPTED])
def test_accepted_run_gets_the_deployment_default_or_the_body_opt_in(
        api, use_sandbox, allow, extra, expected):
    api.configure(use_sandbox=use_sandbox, allow=allow)
    r = api.post(extra)
    assert r.status_code == 202, r.text
    assert len(api.enqueued) == 1
    assert api.enqueued[0]["args"] == [BODY["repo"], BODY["issue_number"], expected]
    assert api.enqueued[0]["args"][2] is expected
    if not allow:
        # Without the opt-in a body can only add the sandbox, never remove it.
        assert expected == (use_sandbox or bool(extra.get("use_sandbox")))


# Every value pydantic reads as False for a `bool | None` field: JSON false,
# the numbers 0 and 0.0, and the strings "0", "false", "f", "n", "no" and "off",
# matched case-insensitively ("FALSE" stands in for the other casings).
@pytest.mark.parametrize(
    "false", [False, 0, 0.0, "0", "false", "FALSE", "f", "n", "no", "off"],
    ids=json.dumps)
def test_explicit_opt_out_is_refused_while_use_sandbox_is_on(api, caplog, false):
    caplog.set_level(logging.WARNING, logger="app.main")
    api.configure(use_sandbox=True, allow=False)

    r = api.post({"use_sandbox": false})

    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert "USE_SANDBOX" in detail and "ALLOW_UNSANDBOXED_RUNS" in detail
    assert api.enqueued == []           # no run started, sandboxed or not
    assert api.manual_events() == []    # and none recorded as enqueued
    assert any(rec.name == "app.main" and rec.levelno == logging.WARNING
               and "use_sandbox=false" in rec.getMessage()
               for rec in caplog.records), "refusal not logged"


def test_refused_opt_out_leaves_the_deployment_runnable(api):
    """The refusal is per request: the same caller's next run, with no
    opt-out, is accepted and sandboxed."""
    api.configure(use_sandbox=True, allow=False)
    assert api.post({"use_sandbox": False}).status_code == 400
    r = api.post()
    assert r.status_code == 202, r.text
    assert [job["args"][2] for job in api.enqueued] == [True]
    assert len(api.manual_events()) == 1


def test_refused_opt_out_uses_no_rate_limit_slot(api, monkeypatch):
    """A refusal starts nothing, so it is checked before the rate limit and
    spends none of the caller's budget. With room for one run, three refusals
    leave that slot free for the next run; only the run after that gets 429."""
    import app.main as am
    monkeypatch.setattr(am, "RUNS_RATE_LIMIT", 1)
    api.configure(use_sandbox=True, allow=False)

    codes = [api.post({"use_sandbox": False}).status_code for _ in range(3)]
    codes += [api.post().status_code, api.post().status_code]

    assert codes == [400, 400, 400, 202, 429]
    assert [job["args"][2] for job in api.enqueued] == [True]


def test_authentication_still_comes_first(api):
    """An unauthenticated caller learns nothing about the sandbox policy."""
    api.configure(use_sandbox=True, allow=False)
    r = api.post({"use_sandbox": False}, headers=None)
    assert r.status_code == 401
    assert api.enqueued == []


def test_the_allowlist_is_checked_before_the_opt_out(api, monkeypatch):
    """A repository outside AGENT_REPO_ALLOWLIST gets 403 whatever the body
    asks of the sandbox; the opt-out refusal (400) is for allowed ones. The
    order is token (401), allowlist (403), opt-out (400), rate limit (429)."""
    import app.main as am
    monkeypatch.setattr(am, "AGENT_REPO_ALLOWLIST", {"octo/allowed"})
    api.configure(use_sandbox=True, allow=False)

    r = api.post({"use_sandbox": False})                   # BODY's repo: not allowed
    assert r.status_code == 403, r.text
    assert "AGENT_REPO_ALLOWLIST" in r.json()["detail"]
    assert "USE_SANDBOX" not in r.json()["detail"]
    assert api.enqueued == [] and api.manual_events() == []

    r = api.post({"repo": "octo/allowed", "use_sandbox": False})
    assert r.status_code == 400, r.text
    assert api.enqueued == []


def test_the_opt_in_is_read_from_the_environment_and_defaults_to_off():
    """ALLOW_UNSANDBOXED_RUNS is a deployment setting read at import with the
    same parsing as USE_SANDBOX (1/true/yes/on, any case); unset, it is off.
    Run in a child with a minimal environment and dotenv stubbed out, so the
    checkout's .env cannot decide the result."""
    child = textwrap.dedent("""
        import importlib, json, os, sys, types
        sys.path.insert(0, sys.argv[1])
        sys.modules["dotenv"] = types.SimpleNamespace(load_dotenv=lambda *a, **k: False)
        out = {}
        for value in json.loads(sys.argv[2]):
            if value is None:
                os.environ.pop("ALLOW_UNSANDBOXED_RUNS", None)
            else:
                os.environ["ALLOW_UNSANDBOXED_RUNS"] = value
            sys.modules.pop("app.main", None)
            out[repr(value)] = importlib.import_module("app.main").ALLOW_UNSANDBOXED_RUNS
        print(json.dumps(out))
    """)
    values = [None, "", "false", "0", "no", "off", "garbage",
              "1", "true", "TRUE", "yes", " on "]
    proc = subprocess.run(
        [sys.executable, "-I", "-c", child, str(ROOT), json.dumps(values)],
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    got = json.loads(proc.stdout.strip().splitlines()[-1])
    assert got == {
        repr(v): v is not None and v.strip().lower() in ("1", "true", "yes", "on")
        for v in values
    }
