"""
tests/test_config_hardening.py
Two configuration fixes outside the worker image (whose checks live in
tests/test_compose_env.py, next to the Dockerfile helpers they share).

scripts/setup_webhook.sh used to put both of its secrets on curl's command
line: the GitHub token as `-H "Authorization: Bearer ..."` and the webhook
secret inside the `-d` JSON body. Every local user can read a running
process's command line (ps, /proc/<pid>/cmdline). The script now hands curl
the token in a mode-0600 header file (`-H @file`), sends bodies on stdin, and
removes the file however it exits. The tests run the real script, copied into
tmp_path (so it finds no .env), against a stub curl on PATH that records every
call: its argv, its stdin, and the header files it was pointed at. One test
runs the real curl against a stand-in for the GitHub API on 127.0.0.1.
The script also settled its API URL before reading .env, so a GitHub
Enterprise GITHUB_API_URL kept there, where the compose stack reads it, was
ignored and the token went to api.github.com; one test gives the copy a .env.
And it now drops trailing slashes from that URL, as agent/github.py does.

The provider adapters used to fall back to os.getenv("LLM_MODEL") when built
without a model, which skipped the guard in agent/providers/__init__.py that
keeps one provider's model id away from the other: AnthropicProvider() with
LLM_MODEL=gemini-3.5-flash sent that id to the Anthropic API. They now use
their provider's DEFAULT_MODELS entry; LLM_MODEL is resolved, with the guard,
by get_provider().

No network: the stub curl, or the loopback stand-in, answers every request,
and the adapter tests block sockets and use dummy keys.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import pytest

from agent.providers import DEFAULT_MODELS, ROLES

ROOT = Path(__file__).resolve().parent.parent
SETUP_WEBHOOK = ROOT / "scripts" / "setup_webhook.sh"

TOKEN = "dummy-ghp-WEBHOOK-0001"
SECRET = "dummy-whsec-WEBHOOK-0002"
CURRENT_CURL = "curl 8.5.0 (x86_64-pc-linux-gnu) libcurl/8.5.0"


# ── scripts/setup_webhook.sh ─────────────────────────────────────────────────

# Stands in for curl. Configured through the environment the script passes on:
# STUB_LOG (one JSON line per call), STUB_RESPONSES ({"METHOD /path": [body,
# status]}), STUB_VERSION (the `curl --version` line) and STUB_HANG ("METHOD
# /path" to block on, after touching STUB_LOG + ".hanging").
STUB_CURL = r'''
import json, os, stat, sys, time
from urllib.parse import urlparse

args = sys.argv[1:]
if args == ["--version"]:
    print(os.environ["STUB_VERSION"])
    sys.exit(0)

call = {"argv": args, "stdin": None, "header_files": {}}
for flag, value in zip(args, args[1:]):
    if flag == "-H" and value.startswith("@"):
        path = value[1:]
        with open(path) as f:
            call["header_files"][path] = {"text": f.read(),
                                          "mode": stat.S_IMODE(os.stat(path).st_mode)}
if "--data-binary" in args:
    call["stdin"] = sys.stdin.read()
with open(os.environ["STUB_LOG"], "a") as f:
    f.write(json.dumps(call) + "\n")

route = args[args.index("-X") + 1] + " " + urlparse(args[-1]).path
if route == os.environ.get("STUB_HANG"):
    open(os.environ["STUB_LOG"] + ".hanging", "w").close()
    time.sleep(60)
body, status = json.loads(os.environ.get("STUB_RESPONSES", "{}")).get(route, ["{}", 200])
sys.stdout.write(f"{body}\n{status}")          # what -w '\n%{http_code}' produces
'''

EXISTING_HOOK = json.dumps([{
    "id": 5, "events": ["issues"], "active": True,
    "config": {"url": "https://old.example.invalid/webhooks/github", "secret": "********"},
}])


class Setup:
    """A copy of the script in tmp_path, with stubs on PATH."""

    def __init__(self, tmp_path: Path):
        self.root = tmp_path
        self.script = tmp_path / "repo" / "scripts" / "setup_webhook.sh"
        self.script.parent.mkdir(parents=True)
        shutil.copy(SETUP_WEBHOOK, self.script)          # no .env next to this copy
        self.stubs = tmp_path / "stubs"
        self.stubs.mkdir()
        curl = self.stubs / "curl"
        curl.write_text(f"#!{sys.executable} -I\n{STUB_CURL}")
        curl.chmod(0o755)
        python3 = self.stubs / "python3"                  # the script parses JSON with it
        python3.write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
        python3.chmod(0o755)
        self.tmpdir = tmp_path / "tmp"                    # where mktemp puts the header file
        self.tmpdir.mkdir()
        self.log = tmp_path / "curl.log"

    def env(self, responses: dict, version: str, hang: str | None) -> dict[str, str]:
        env = {"PATH": f"{self.stubs}:/usr/bin:/bin", "HOME": str(self.root), "LANG": "C.UTF-8",
               "TMPDIR": str(self.tmpdir), "GITHUB_TOKEN": TOKEN, "GITHUB_WEBHOOK_SECRET": SECRET,
               "STUB_LOG": str(self.log), "STUB_RESPONSES": json.dumps(responses),
               "STUB_VERSION": version}
        if hang:
            env["STUB_HANG"] = hang
        return env

    def run(self, *args: str, responses: dict | None = None, version: str = CURRENT_CURL):
        return subprocess.run(["bash", str(self.script), "--repo", "octo/demo", *args],
                              env=self.env(responses or {}, version, None),
                              capture_output=True, text=True, timeout=120)

    def calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]


def route(call: dict) -> str:
    argv = call["argv"]
    return argv[argv.index("-X") + 1] + " " + urlparse(argv[-1]).path


def assert_no_secret_in_any_argv(calls: list[dict]) -> None:
    for call in calls:
        exposed = [name for name, value in (("GITHUB_TOKEN", TOKEN), ("GITHUB_WEBHOOK_SECRET", SECRET))
                   if any(value in arg for arg in call["argv"])]
        assert exposed == [], f"{route(call)} put {exposed} on curl's command line"


def assert_token_only_in_a_private_header_file(call: dict) -> None:
    assert not any("Authorization" in arg for arg in call["argv"]), call["argv"]
    assert len(call["header_files"]) == 1, call["argv"]
    (header,) = call["header_files"].values()
    assert header == {"text": f"Authorization: Bearer {TOKEN}\n", "mode": 0o600}, header["mode"]


def test_setup_keeps_both_secrets_off_curls_command_line(tmp_path):
    setup = Setup(tmp_path)
    proc = setup.run("--url", "https://hooks.example.invalid", responses={
        "GET /repos/octo/demo/hooks": ["[]", 200],
        "POST /repos/octo/demo/hooks": ['{"id": 7}', 201],
    })
    calls = setup.calls()
    assert_no_secret_in_any_argv(calls)
    assert proc.returncode == 0, proc.stderr
    assert "[ok] webhook #7 created -> https://hooks.example.invalid/webhooks/github" in proc.stdout

    assert [route(c) for c in calls] == ["GET /repos/octo/demo/hooks", "POST /repos/octo/demo/hooks"]
    for call in calls:
        assert_token_only_in_a_private_header_file(call)
    get, post = calls
    assert get["stdin"] is None
    argv = post["argv"]
    assert argv[argv.index("--data-binary") + 1] == "@-" and "-d" not in argv, argv
    body = json.loads(post["stdin"])
    assert body["config"]["secret"] == SECRET
    assert body["config"]["url"] == "https://hooks.example.invalid/webhooks/github"

    assert list(setup.tmpdir.iterdir()) == [], "the header file was left behind"
    output = proc.stdout + proc.stderr
    assert TOKEN not in output and SECRET not in output


@pytest.mark.parametrize("args, routes", [
    (["--url", "https://new.example.invalid"],
     ["GET /repos/octo/demo/hooks", "PATCH /repos/octo/demo/hooks/5"]),
    (["--list"], ["GET /repos/octo/demo/hooks"]),
    (["--ping"], ["GET /repos/octo/demo/hooks", "POST /repos/octo/demo/hooks/5/pings"]),
    (["--delete"], ["GET /repos/octo/demo/hooks", "DELETE /repos/octo/demo/hooks/5"]),
])
def test_every_action_keeps_the_secrets_off_the_command_line(tmp_path, args, routes):
    setup = Setup(tmp_path)
    proc = setup.run(*args, responses={
        "GET /repos/octo/demo/hooks": [EXISTING_HOOK, 200],
        "PATCH /repos/octo/demo/hooks/5": ['{"id": 5}', 200],
        "POST /repos/octo/demo/hooks/5/pings": ["", 204],
        "DELETE /repos/octo/demo/hooks/5": ["", 204],
    })
    calls = setup.calls()
    assert_no_secret_in_any_argv(calls)
    assert proc.returncode == 0, proc.stderr
    assert [route(c) for c in calls] == routes
    for call in calls:
        assert_token_only_in_a_private_header_file(call)
        # Only the hook update sends a body, and it goes on stdin.
        assert (call["stdin"] is not None) == route(call).startswith("PATCH"), route(call)
    if routes[-1].startswith("PATCH"):
        assert json.loads(calls[-1]["stdin"])["config"]["secret"] == SECRET
    assert list(setup.tmpdir.iterdir()) == []


@pytest.fixture
def loopback_github():
    """A stand-in for the GitHub API on 127.0.0.1 that records what arrives."""
    received = []
    routes = {"GET /repos/octo/demo/hooks": ("[]", 200),
              "POST /repos/octo/demo/hooks": ('{"id": 9}', 201)}

    class Handler(BaseHTTPRequestHandler):
        def _serve(self):
            length = int(self.headers.get("Content-Length") or 0)
            received.append({"route": f"{self.command} {self.path}",
                             "authorization": self.headers.get_all("Authorization"),
                             "content_type": self.headers.get("Content-Type"),
                             "body": self.rfile.read(length).decode() if length else ""})
            payload, status = routes.get(f"{self.command} {self.path}", ("{}", 200))
            data = payload.encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PATCH = do_DELETE = _serve

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", received
    finally:
        server.shutdown()
        server.server_close()


def test_the_real_curl_sends_the_header_file_and_the_body_on_stdin(tmp_path, loopback_github):
    """The stub only shows what curl is given; this shows that curl, given
    that, sends one Authorization header and the hook JSON."""
    real_curl = shutil.which("curl")
    if real_curl is None:
        pytest.skip("curl is not installed")
    api, received = loopback_github
    setup = Setup(tmp_path)
    (setup.stubs / "curl").unlink()
    (setup.stubs / "curl").symlink_to(real_curl)
    proc = subprocess.run(
        ["bash", str(setup.script), "--repo", "octo/demo", "--url", "https://hooks.example.invalid"],
        env={**setup.env({}, CURRENT_CURL, None), "GITHUB_API_URL": api},
        capture_output=True, text=True, timeout=120)
    if "is too old" in proc.stderr:
        pytest.skip(proc.stderr.strip())
    assert proc.returncode == 0, proc.stderr

    assert [r["route"] for r in received] == ["GET /repos/octo/demo/hooks", "POST /repos/octo/demo/hooks"]
    assert all(r["authorization"] == [f"Bearer {TOKEN}"] for r in received), \
        [len(r["authorization"] or []) for r in received]
    post = received[1]
    assert post["content_type"] == "application/json"
    assert json.loads(post["body"])["config"]["secret"] == SECRET
    assert list(setup.tmpdir.iterdir()) == []


@pytest.mark.parametrize("exported", [None, "https://exported.example.invalid/api/v3"])
def test_the_token_goes_to_the_github_api_url_from_dotenv(tmp_path, exported):
    """A GitHub Enterprise deployment keeps GITHUB_API_URL and GITHUB_TOKEN in
    .env. A value already exported still wins, as for every other setting."""
    setup = Setup(tmp_path)
    ghe, ghe_token = "https://ghe.example.invalid/api/v3", "dummy-ghe-token-WEBHOOK-0003"
    (setup.script.parent.parent / ".env").write_text(
        f"GITHUB_TOKEN={ghe_token}\nGITHUB_API_URL={ghe}\n")
    env = setup.env({}, CURRENT_CURL, None)
    del env["GITHUB_TOKEN"]
    if exported:
        env["GITHUB_API_URL"] = exported
    proc = subprocess.run(["bash", str(setup.script), "--repo", "octo/demo", "--list"],
                          env=env, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    (call,) = setup.calls()
    assert call["argv"][-1] == f"{exported or ghe}/repos/octo/demo/hooks", call["argv"]
    (header,) = call["header_files"].values()
    assert header["text"] == f"Authorization: Bearer {ghe_token}\n"
    assert list(setup.tmpdir.iterdir()) == []


@pytest.mark.parametrize("api", ["https://ghe.example.invalid/api/v3/",
                                 "https://ghe.example.invalid/api/v3//"])
def test_a_trailing_slash_on_the_github_api_url_is_dropped(tmp_path, api):
    """As agent/github.py does: the script used to request
    '.../api/v3//repos/...' for a GITHUB_API_URL that ends in a slash."""
    setup = Setup(tmp_path)
    proc = subprocess.run(["bash", str(setup.script), "--repo", "octo/demo", "--list"],
                          env={**setup.env({}, CURRENT_CURL, None), "GITHUB_API_URL": api},
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    (call,) = setup.calls()
    assert call["argv"][-1] == "https://ghe.example.invalid/api/v3/repos/octo/demo/hooks", call["argv"]


def test_the_header_file_is_removed_when_github_refuses(tmp_path):
    setup = Setup(tmp_path)
    proc = setup.run("--list", responses={"GET /repos/octo/demo/hooks": ['{"message": "Bad credentials"}', 401]})
    assert proc.returncode == 1
    assert "GitHub rejected the token (401)" in proc.stderr
    assert len(setup.calls()) == 1
    assert list(setup.tmpdir.iterdir()) == []


def test_a_curl_too_old_for_header_files_is_refused_before_any_request(tmp_path):
    """Before 7.55, curl would send "@/tmp/..." as a header: no Authorization,
    and a 401 that blames the token."""
    setup = Setup(tmp_path)
    proc = setup.run("--list", version="curl 7.29.0 (x86_64-redhat-linux-gnu) libcurl/7.29.0")
    assert proc.returncode == 1
    assert "7.55 or newer" in proc.stderr
    assert setup.calls() == []
    assert list(setup.tmpdir.iterdir()) == []


def test_the_header_file_is_removed_on_ctrl_c(tmp_path):
    """Ctrl-C reaches the script and curl alike (the terminal signals the
    whole process group) while a request is in flight."""
    setup = Setup(tmp_path)
    proc = subprocess.Popen(["bash", str(setup.script), "--repo", "octo/demo", "--list"],
                            env=setup.env({}, CURRENT_CURL, hang="GET /repos/octo/demo/hooks"),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    try:
        deadline = time.monotonic() + 60
        hanging = Path(f"{setup.log}.hanging")
        while not hanging.exists():
            assert proc.poll() is None and time.monotonic() < deadline, proc.poll()
            time.sleep(0.05)
        assert len(list(setup.tmpdir.iterdir())) == 1      # the header file, while curl runs
        os.killpg(proc.pid, signal.SIGINT)
        proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
    assert proc.returncode != 0
    assert list(setup.tmpdir.iterdir()) == []


# ── the provider adapters' default model ─────────────────────────────────────

@pytest.fixture
def offline_keys(monkeypatch):
    """Dummy keys for both SDK clients and no network: building an adapter
    needs neither a real key nor a connection."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy-anthropic-ADAPTER-0001")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini-ADAPTER-0002")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    def refuse(*args, **kwargs):
        raise OSError("network access is blocked in this test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    for name in ("LLM_PROVIDER", "LLM_MODEL", "LLM_FALLBACK_MODEL",
                 *(f"{r.upper()}_{k}" for r in ROLES for k in ("PROVIDER", "MODEL"))):
        monkeypatch.delenv(name, raising=False)


def build_adapter(provider: str, **kwargs):
    if provider == "anthropic":
        from agent.providers.anthropic_provider import AnthropicProvider
        return AnthropicProvider(**kwargs)
    from agent.providers.gemini_provider import GeminiProvider
    return GeminiProvider(**kwargs)


OTHER_PROVIDERS_MODEL = {"anthropic": "gemini-3.5-flash", "gemini": "claude-opus-4-8"}


@pytest.mark.parametrize("provider", sorted(DEFAULT_MODELS))
def test_an_adapter_built_without_a_model_never_takes_another_providers_id(
        provider, monkeypatch, offline_keys):
    monkeypatch.setenv("LLM_MODEL", OTHER_PROVIDERS_MODEL[provider])
    assert build_adapter(provider).model == DEFAULT_MODELS[provider]


@pytest.mark.parametrize("provider, model", [("anthropic", "claude-haiku-4-5"),
                                             ("gemini", "gemini-2.5-pro")])
def test_an_adapter_uses_the_model_it_is_given(provider, model, monkeypatch, offline_keys):
    monkeypatch.setenv("LLM_MODEL", OTHER_PROVIDERS_MODEL[provider])
    assert build_adapter(provider, model=model).model == model


@pytest.mark.parametrize("provider, fitting", [("anthropic", "claude-sonnet-4-6"),
                                               ("gemini", "gemini-2.5-pro")])
def test_get_provider_still_applies_llm_model_to_the_real_adapters(
        provider, fitting, monkeypatch, offline_keys):
    """LLM_MODEL is configuration for get_provider(), which keeps an id that
    fits the provider and drops one that names the other provider's model."""
    from agent.providers import get_provider

    monkeypatch.setenv("LLM_PROVIDER", provider)
    monkeypatch.setenv("LLM_MODEL", fitting)
    assert get_provider().model == fitting
    monkeypatch.setenv("LLM_MODEL", OTHER_PROVIDERS_MODEL[provider])
    assert get_provider().model == DEFAULT_MODELS[provider]
