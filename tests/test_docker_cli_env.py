"""
tests/test_docker_cli_env.py
The docker CLI runs without the worker's secrets.

agent/sandbox.py drives Docker through the `docker` CLI, and each of those
commands is a child process of the worker. An exec'd child is dumpable again
(workers.make_non_dumpable covers only the worker's own processes), so any
process of the worker's user can read its /proc/<pid>/environ while it runs.
These children used to inherit the worker's whole environment: GITHUB_TOKEN,
the LLM keys, GITHUB_WEBHOOK_SECRET, AGENT_API_TOKEN, DATABASE_URL. Now
docker_available() and every Sandbox command get the shared scrubbed copy
(agent/envscrub.py) that keeps DOCKER_*, which still holds everything the CLI
uses to find and reach its daemon. Nothing from the worker's environment is
handed on to the container either.

Also: what the docker CLI prints is decoded without ever raising, any byte
that does not decode replaced. A sandboxed test run prints whatever the
repository's code writes, and one byte that was not UTF-8 used to cost the
run its output and exit code.

Offline, no Docker: a stand-in docker CLI (and chmod) on PATH that records how
it was started, and a recording runner. Each test replaces the whole
environment with one made of dummy values, so nothing real can reach a log.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import agent.envscrub as envscrub
import agent.loop as loop_mod
from agent.sandbox import Sandbox, docker_available

pytestmark = pytest.mark.skipif(os.name != "posix", reason="needs POSIX executables and uids")

SECRETS = {
    "GITHUB_TOKEN": "dummy-ghp-DOCKERCLI-0001",
    "ANTHROPIC_API_KEY": "dummy-anthropic-DOCKERCLI-0002",
    "GEMINI_API_KEY": "dummy-gemini-DOCKERCLI-0003",
    "GITHUB_WEBHOOK_SECRET": "dummy-webhook-DOCKERCLI-0004",
    "AGENT_API_TOKEN": "dummy-api-DOCKERCLI-0005",
    "DATABASE_URL": "postgresql://agent:dummy-db-DOCKERCLI-0006@postgres/x",
    "REDIS_URL": "redis://:dummy-redis-DOCKERCLI-0007@redis:6379/0",
    "MY_SERVICE_PASSWORD": "dummy-pattern-DOCKERCLI-0008",   # removed by pattern
}

# What the docker CLI reads to choose and reach its daemon, and the proxies
# and SSH agent it may go through: all of it must still arrive.
DOCKER_SETTINGS = {
    "DOCKER_HOST": "unix:///run/dummy/docker.sock",
    "DOCKER_CONFIG": "/etc/docker-cli",
    "DOCKER_CERT_PATH": "/etc/dummy-docker-certs",
    "DOCKER_TLS_VERIFY": "1",
    "DOCKER_CONTEXT": "default",
    "HTTP_PROXY": "http://proxy.invalid:3128",
    "HTTPS_PROXY": "http://proxy.invalid:3128",
    "NO_PROXY": "localhost,127.0.0.1",
    "http_proxy": "http://proxy.invalid:3128",
    "https_proxy": "http://proxy.invalid:3128",
    "no_proxy": "localhost,127.0.0.1",
    "SSH_AUTH_SOCK": "/tmp/dummy-ssh-agent.sock",
    "XDG_RUNTIME_DIR": "/run/user/1001",
}

# Stands in for both docker and chmod: records its argv and environment as one
# JSON line in LOG (set above this text), then answers as docker would. A test
# can put raw bytes beside LOG: those in LOG + ".stderr" go to stderr in every
# docker answer, and those in LOG + ".tests" are a test run's output (an exec
# other than the start-up probe), on stdout and stderr, and it then exits 1.
STUB = r'''
import json, os, sys
args = [os.path.basename(sys.argv[0])] + sys.argv[1:]
with open(LOG, "a") as f:
    f.write(json.dumps({"argv": args, "env": dict(os.environ)}) + "\n")

def planted(suffix):
    try:
        with open(LOG + suffix, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return b""

if args[0] == "docker":
    sys.stderr.buffer.write(planted(".stderr"))
if args[0] == "docker" and args[1] == "version":
    print("27.3.1")
elif args[0] == "docker" and args[1] == "run":
    print("cid-0001")
elif args[0] == "docker" and args[1] == "exec" and "command -v timeout" in args[-1]:
    print("yes")
elif args[0] == "docker" and args[1] == "exec" and planted(".tests"):
    sys.stdout.buffer.write(planted(".tests"))
    sys.stderr.buffer.write(planted(".tests"))
    sys.exit(1)
elif args[0] == "docker" and args[1] == "exec":
    print("1 passed in 0.01s")
'''


@pytest.fixture
def worker_env(tmp_path, monkeypatch) -> Path:
    """A worker's environment made of dummy values only: its secrets, the
    docker CLI's settings, HOME, and PATH with the stand-in docker and chmod
    first. Everything else is removed for the test. Returns the call log."""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    log = tmp_path / "calls.jsonl"
    for name in ("docker", "chmod"):
        stub = stubs / name
        stub.write_text(f"#!{sys.executable} -I\nLOG = {str(log)!r}\n{STUB}")
        stub.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    for name in list(os.environ):
        monkeypatch.delenv(name)
    for name, value in {**SECRETS, **DOCKER_SETTINGS, "PATH": f"{stubs}:/usr/bin:/bin",
                        "HOME": str(home), "LANG": "C.UTF-8"}.items():
        monkeypatch.setenv(name, value)
    return log


def _drive_a_sandbox(tmp_path: Path, **kwargs) -> None:
    """What a sandboxed run makes Docker do: start (with the chmod that a
    container user other than the host's needs), test runs, the freeze
    check before host-side work, and removal."""
    ws = tmp_path / "ws"
    ws.mkdir()
    other = os.getuid() + 1
    sb = Sandbox(ws, docker_bin="docker", user=f"{other}:{other}", **kwargs)
    sb.start()
    sb.run_tests()
    sb.exec("echo again")
    sb.ensure_frozen()
    sb.close()


def _recording_runner(calls: list):
    """A Sandbox runner that records each call's argv and keyword arguments."""
    def run(argv, **kw):
        argv = [str(a) for a in argv]
        calls.append((argv, kw))
        out = ""
        if argv[0] == "docker" and argv[1] == "run":
            out = "cid-0001\n"
        elif argv[0] == "docker" and argv[1] == "exec":
            out = "yes\n" if "command -v timeout" in argv[-1] else "1 passed in 0.01s\n"
        return subprocess.CompletedProcess(argv, 0, out, "")
    return run


def test_docker_cli_children_get_no_worker_secret(worker_env, tmp_path):
    """The production path: subprocess.run, the docker CLI found on PATH."""
    assert docker_available("docker") is True
    _drive_a_sandbox(tmp_path)

    calls = [json.loads(line) for line in worker_env.read_text().splitlines()]
    seen = {c["argv"][1] if c["argv"][0] == "docker" else c["argv"][0] for c in calls}
    assert seen == {"version", "chmod", "run", "exec", "pause", "unpause", "rm"}, seen
    for call in calls:
        env = call["env"]
        leaked = sorted(name for name, value in SECRETS.items()
                        if name in env or any(value in v for v in env.values()))
        assert leaked == [], (call["argv"][:2], leaked)
        assert {name: env.get(name) for name in DOCKER_SETTINGS} == DOCKER_SETTINGS, call["argv"][:2]
        assert (env.get("PATH"), env.get("HOME")) == (os.environ["PATH"], os.environ["HOME"])


def test_an_injected_runner_is_handed_the_same_environment(worker_env, tmp_path, monkeypatch):
    """Sandbox(runner=...) is how the lifecycle is tested without a daemon; it
    gets the env= that subprocess.run would, for every command, chmod too."""
    # No real docker setting matches a secret pattern; this made-up one shows
    # that a DOCKER_* name passes all the same.
    monkeypatch.setenv("DOCKER_MADE_UP_TOKEN", "a docker setting, not a worker secret")
    calls: list = []
    _drive_a_sandbox(tmp_path, runner=_recording_runner(calls))

    expected = envscrub.scrubbed_env(keep_prefixes=("DOCKER_",))
    assert not set(SECRETS) & set(expected)
    assert expected["DOCKER_MADE_UP_TOKEN"] == "a docker setting, not a worker secret"
    assert [argv[0] for argv, _ in calls].count("chmod") == 1
    for argv, kw in calls:
        assert kw.get("env") == expected, argv[:2]


def test_the_container_is_handed_nothing_from_the_worker_environment(worker_env, tmp_path):
    """`docker run` gives a container only the variables its command line
    names, and a bare `--env NAME` would copy the CLI's own value. The two
    named are HOME=/tmp and PYTHONDONTWRITEBYTECODE=1, with their values;
    `docker exec` names none, and no command line carries a secret."""
    calls: list = []
    _drive_a_sandbox(tmp_path, runner=_recording_runner(calls))

    docker_calls = [argv for argv, _ in calls if argv[0] == "docker"]
    assert {argv[1] for argv in docker_calls} >= {"run", "exec"}
    for argv in docker_calls:
        named = [argv[i + 1] for i, arg in enumerate(argv[:-1]) if arg in ("-e", "--env")]
        expected = ["HOME=/tmp", "PYTHONDONTWRITEBYTECODE=1"] if argv[1] == "run" else []
        assert named == expected, argv
        assert not any(arg.startswith("--env") and arg != "--env" for arg in argv), argv
        assert not any(value in arg for arg in argv for value in SECRETS.values()), argv


# ── output that is not UTF-8 ─────────────────────────────────────────────────

def test_test_output_that_is_not_utf8_still_reaches_the_coder_and_the_gate(worker_env, tmp_path):
    """Repository code chooses what its tests print. One byte that is not
    UTF-8 made the sandbox's strict decoding raise UnicodeDecodeError, which
    is not a SandboxError: the Coder's run_tests tool failed without the
    test output, and run_test_suite returned -1 (no result), so a baseline
    was lost and a suite the change broke was reported as an error, not a
    regression. Such bytes become U+FFFD, and the exit code survives."""
    Path(f"{worker_env}.tests").write_bytes(
        b'FAILED test_x.py::test_bin - assert b"\xff\xfe" == b""\n\xff\xfe 1 failed in 0.01s\n')
    ws = tmp_path / "ws"
    ws.mkdir()
    sb = Sandbox(ws, docker_bin="docker", user=f"{os.getuid()}:{os.getgid()}")
    sb.start()

    out = sb.run_tests()
    assert out.startswith("exit code: 1\n") and "\ufffd" in out and "1 failed" in out, out
    assert loop_mod.default_tools(ws, sandbox=sb, retrieval=False)["run_tests"][1]({}) == out
    assert loop_mod.run_test_suite(ws, sandbox=sb) == (1, out.partition("\n")[2])
    sb.close()


def test_a_docker_answer_that_is_not_utf8_is_text_not_an_exception(worker_env, tmp_path):
    """Every docker command decodes its output the same way, so a stray byte
    in any answer (a message from the daemon, say) cannot make the
    availability check, the start, a freeze or the removal raise."""
    Path(f"{worker_env}.stderr").write_bytes(b"\xff\xfe\n")
    assert docker_available("docker") is True
    _drive_a_sandbox(tmp_path)

    calls = [json.loads(line) for line in worker_env.read_text().splitlines()]
    assert {c["argv"][1] for c in calls if c["argv"][0] == "docker"} == \
        {"version", "run", "exec", "pause", "unpause", "rm"}
