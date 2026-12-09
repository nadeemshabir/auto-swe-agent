"""
tests/test_compose_env.py
docker-compose.yml and the worker image, checked against the code.

Under docker-compose a setting reaches the api and worker only through their
`environment:` — in practice the shared x-agent-env block. The images contain
no .env (docker/*.Dockerfile copy only the source) and no service has an
env_file, so Compose reads .env only to fill in the ${...} references. A
setting the block does not list is silently ignored: .env says one thing, the
container runs the code default. That is how VERIFY_TESTS, REPO_MAP_TOKENS,
RETRIEVAL_MAX_DISTANCE, EMBED_MODEL, EMBED_TOKEN_LIMIT, the SANDBOX_* limits
and others ended up unconfigurable under compose. The first half of this file
collects every environment variable the service code reads (AST, so helpers
and f-string names count) and holds docker-compose.yml to it.

The second half checks docker/worker.Dockerfile for the defects found next to
it: the Docker CLI's architecture, the embedding model pre-downloaded and the
system git identity written where appuser never reads them, and the
docker-group fallback that silently left appuser without socket access. Then
what keeps one run's untrusted code out of later runs and away from the
worker's secrets: a read-only /app with the embedding cache moved out of it
(and compose never blanking that setting), Python's user site-packages and the
docker CLI's configuration kept out of appuser's writable home, and a
healthcheck that hands the container's environment, and with it every secret,
only to processes no other process of appuser's can read, and none of it to
its probe.

No Docker and no network: YAML, AST and text, plus the image's Docker CLI step
run by /bin/sh against stub curl, tar and dpkg, its git step run against a git
config redirected into tmp_path, its /app permission step run on a scratch
tree, and its healthcheck run as Docker runs it (exec form), from copies made
by the image's own install step, against a stub celery, and once against the
real one with an in-memory broker.
"""

from __future__ import annotations

import ast
import json
import logging
import os
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import pytest
import yaml  # PyYAML; installed with chromadb (requirements.txt)

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ROOT / "docker-compose.yml"
ENV_EXAMPLE = ROOT / ".env.example"
WORKER_DOCKERFILE = ROOT / "docker" / "worker.Dockerfile"

# The service that runs the code under each path; the first match wins.
SERVICES_BY_PATH = (
    ("db/migrations/", ("migrate",)),
    ("db/", ("api", "worker")),
    ("app/", ("api",)),
    ("agent/", ("worker",)),
    ("workers/", ("worker",)),
)

# Read by the code, deliberately NOT passed through compose.
NOT_PASSED = {
    # git reads both itself, from the environment of every git process. Compose
    # would have to give them a non-empty default (github.configure_identity
    # would otherwise set an empty identity, which git refuses to commit with),
    # so they would always be set in the worker and override the identity that
    # a target repository's own tests configure for their fixture repos. Under
    # compose the agent commits as the code default, auto-swe-agent; a
    # docker-compose.override.yml can still set them for the worker.
    "GIT_AUTHOR_NAME": "git's own variable (see above)",
    "GIT_AUTHOR_EMAIL": "git's own variable (see above)",
    # The docker CLI's own variable. The orchestrator reads it only to tell
    # whether the worker can reach a Docker daemon. Under compose that daemon
    # is the host's socket, mounted at /var/run/docker.sock; ${DOCKER_HOST}
    # would hand the worker whatever the operator's shell exports for the
    # host (rootless Docker sets one), which means nothing in the container.
    "DOCKER_HOST": "the docker CLI's own variable (see above)",
}

# Passed by compose although no os.getenv in the code reads them.
COMPOSE_ONLY = {
    "PYTHONPATH": "read by the Python interpreter",
    "ANTHROPIC_API_KEY": "read by the anthropic SDK",
    "GEMINI_API_KEY": "read by the google-genai SDK",
}

# Compose defaults that differ from the code's on purpose.
INTENTIONAL_DEFAULTS = {
    "LLM_PROVIDER": "the shipped setup is Gemini (.env.example); the code's floor is anthropic",
    "SANDBOX_IMAGE": "compose uses the image docker/build-sandbox.sh builds",
}


# ── the code side: every environment read in agent/, workers/, app/, db/ ────

NONLITERAL = "<computed>"   # a default computed at run time


@dataclass(frozen=True)
class EnvRead:
    name: str
    where: str          # "path:line"
    default: str | None  # None = no default; NONLITERAL = computed
    numeric: bool       # the value goes straight into int() or float()


def _is_direct_read(call: ast.Call) -> bool:
    """os.getenv(...), getenv(...) or os.environ.get(...)."""
    f = call.func
    if isinstance(f, ast.Attribute) and f.attr == "getenv":
        return True
    if isinstance(f, ast.Name) and f.id == "getenv":
        return True
    return (isinstance(f, ast.Attribute) and f.attr == "get"
            and isinstance(f.value, ast.Attribute) and f.value.attr == "environ")


def _env_helpers(tree: ast.Module) -> dict[str, tuple[ast.FunctionDef, ast.Call]]:
    """Module-level functions that read the variable named by their first
    parameter, e.g. `def _env(name): return (os.getenv(name) or "").strip()`,
    directly or through another such helper (`_global_model(var, ...)` calls
    `_env(var)`). Maps each to the read it makes; its call sites are the real
    reads."""
    helpers: dict[str, tuple[ast.FunctionDef, ast.Call]] = {}
    found = True
    while found:                     # to a fixed point: helpers of helpers
        found = False
        for fn in tree.body:
            if not isinstance(fn, ast.FunctionDef) or not fn.args.args or fn.name in helpers:
                continue
            param = fn.args.args[0].arg
            for node in ast.walk(fn):
                if (isinstance(node, ast.Call) and node.args
                        and isinstance(node.args[0], ast.Name) and node.args[0].id == param
                        and (_is_direct_read(node) or _helper_name(node) in helpers)):
                    helpers[fn.name] = (fn, node)
                    found = True
                    break
    return helpers


def _helper_name(call: ast.Call) -> str | None:
    return call.func.id if isinstance(call.func, ast.Name) else None


def _bindings(fn: ast.FunctionDef, call: ast.Call) -> dict[str, ast.AST]:
    """Parameter name -> argument for one call of `fn`, defaults included."""
    params = fn.args.args
    bound = dict(zip((p.arg for p in params[len(params) - len(fn.args.defaults):]),
                     fn.args.defaults))
    bound.update(zip((p.arg for p in params), call.args))
    bound.update((k.arg, k.value) for k in call.keywords if k.arg)
    return bound


def _default(read: ast.Call, bindings: dict[str, ast.AST] | None = None) -> str | None:
    arg = read.args[1] if len(read.args) > 1 else next(
        (k.value for k in read.keywords if k.arg == "default"), None)
    if arg is None:
        return None
    if bindings and isinstance(arg, ast.Name) and arg.id in bindings:
        arg = bindings[arg.id]
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    return NONLITERAL


def _helper_default(call: ast.Call, helpers, outer: dict[str, ast.AST] | None = None) -> str | None:
    """The default of the read a helper call makes, followed down the chain
    of helpers to the os.getenv at the bottom."""
    if _is_direct_read(call):
        return _default(call, outer)
    fn, inner = helpers[_helper_name(call)]
    bound = _bindings(fn, call)
    if outer:
        bound = {k: outer.get(v.id, v) if isinstance(v, ast.Name) else v
                 for k, v in bound.items()}
    return _helper_default(inner, helpers, bound)


@lru_cache(maxsize=None)
def _placeholders() -> dict[str, tuple[str, ...]]:
    """Values of the f-string placeholders the code builds variable names
    from: agent/providers/__init__.py reads f"{prefix}_PROVIDER" and
    f"{prefix}_MODEL" with prefix = role.upper() for each role in ROLES."""
    tree = ast.parse((ROOT / "agent" / "providers" / "__init__.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "ROLES" for t in node.targets):
            return {"prefix": tuple(r.upper() for r in ast.literal_eval(node.value))}
    raise AssertionError("ROLES not found in agent/providers/__init__.py")


def _names(arg: ast.AST, where: str) -> list[str]:
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return [arg.value]
    if isinstance(arg, ast.JoinedStr):
        names = [""]
        for part in arg.values:
            if isinstance(part, ast.Constant):
                names = [n + part.value for n in names]
            elif (isinstance(part, ast.FormattedValue) and isinstance(part.value, ast.Name)
                    and part.value.id in _placeholders()):
                names = [n + v for n in names for v in _placeholders()[part.value.id]]
            else:
                break
        else:
            return names
    raise AssertionError(
        f"{where}: cannot work out which environment variable "
        f"{ast.unparse(arg)} names; teach _names/_placeholders in this test")


@lru_cache(maxsize=None)
def collect_env_reads() -> tuple[EnvRead, ...]:
    reads = []
    for package in ("agent", "workers", "app", "db"):
        for path in sorted((ROOT / package).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            parents = {child: node for node in ast.walk(tree)
                       for child in ast.iter_child_nodes(node)}
            helpers = _env_helpers(tree)
            # A helper's own reads use its parameter as the name; its call
            # sites are counted instead.
            inside_helpers = {
                id(node) for fn, _ in helpers.values() for node in ast.walk(fn)
                if isinstance(node, ast.Call) and node.args
                and isinstance(node.args[0], ast.Name) and node.args[0].id == fn.args.args[0].arg
                and (_is_direct_read(node) or _helper_name(node) in helpers)
            }
            for node in ast.walk(tree):
                where = f"{rel}:{getattr(node, 'lineno', '?')}"
                if isinstance(node, ast.Call) and id(node) in inside_helpers:
                    continue
                if isinstance(node, ast.Call) and _is_direct_read(node):
                    names, default = _names(node.args[0], where), _default(node)
                elif isinstance(node, ast.Call) and _helper_name(node) in helpers:
                    names, default = _names(node.args[0], where), _helper_default(node, helpers)
                elif (isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load)
                        and isinstance(node.value, ast.Attribute) and node.value.attr == "environ"):
                    names, default = _names(node.slice, where), None
                else:
                    continue
                parent = parents.get(node)
                numeric = (isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name)
                           and parent.func.id in ("int", "float")
                           and bool(parent.args) and parent.args[0] is node)
                reads += [EnvRead(n, where, default, numeric) for n in names]
    return tuple(reads)


def reads_by_name() -> dict[str, list[EnvRead]]:
    out: dict[str, list[EnvRead]] = {}
    for read in collect_env_reads():
        out.setdefault(read.name, []).append(read)
    return out


def services_for(where: str) -> tuple[str, ...]:
    return next(services for prefix, services in SERVICES_BY_PATH if where.startswith(prefix))


# ── the compose side ─────────────────────────────────────────────────────────

INTERPOLATION = re.compile(r"\$\{(?P<name>\w+)(?:(?P<op>:?[-?+])(?P<arg>[^}]*))?\}|\$(?P<bare>\w+)")


@lru_cache(maxsize=None)
def compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))   # resolves <<: *agent-env


def service_environment(service: str) -> dict[str, str]:
    env = compose()["services"][service].get("environment") or {}
    if isinstance(env, list):
        env = dict(item.split("=", 1) if "=" in item else (item, "") for item in env)
    return {str(k): "" if v is None else str(v) for k, v in env.items()}


def can_be_empty(value: str) -> bool:
    """Whether Compose can hand the container an empty string for this value."""
    m = INTERPOLATION.fullmatch(value)
    if m is None:
        return value == ""           # literal text: fixed
    if m["bare"] or m["op"] is None:
        return True                  # $NAME / ${NAME}: unset or blank -> ""
    if m["op"] == ":-":
        return m["arg"] == ""        # the default covers unset AND blank
    if m["op"] == ":?":
        return False                 # unset or blank aborts `docker compose up`
    return True                      # -, ?, :+, +: a blank value gets through


def compose_default(value: str) -> str | None:
    m = INTERPOLATION.fullmatch(value)
    return m["arg"] if m and m["op"] == ":-" else None


# ── tests: compose against the code ──────────────────────────────────────────

def test_the_collector_finds_every_kind_of_read():
    """Guards the guard: if the AST walk broke, every test below would pass."""
    reads = reads_by_name()
    assert any(r.numeric and r.default == "2" for r in reads["MAX_REVIEW_ROUNDS"])
    assert any(r.numeric for r in reads["GEMINI_RETRY_BASE_DELAY"])          # float()
    assert {r.default for r in reads["VERIFY_TESTS"]} == {"true"}
    assert {r.default for r in reads["USE_SANDBOX"]} == {"false"}            # via _envflag
    assert {"LLM_FALLBACK_MODEL", "PLANNER_PROVIDER", "CODER_MODEL",
            "REVIEWER_PROVIDER"} <= reads.keys()                             # via _env, f-strings
    assert {"DATABASE_URL", "RUNS_RATE_LIMIT", "SANDBOX_USER"} <= reads.keys()


def test_every_setting_the_code_reads_reaches_its_container():
    missing = sorted({
        f"{read.name} (read at {read.where}) is not passed to the {service} service"
        for read in collect_env_reads() if read.name not in NOT_PASSED
        for service in services_for(read.where)
        if read.name not in service_environment(service)
    })
    assert not missing, (
        "Add each to x-agent-env in docker-compose.yml as ${NAME:-<code default>} "
        "(or to NOT_PASSED in this test, with the reason):\n  " + "\n  ".join(missing))


def test_compose_passes_only_settings_the_code_reads():
    """A stale or misspelt name in x-agent-env is a setting that does nothing."""
    read = reads_by_name().keys()
    unread = sorted({name for service in ("api", "worker")
                     for name in service_environment(service)
                     if name not in read and name not in COMPOSE_ONLY})
    assert not unread, f"passed by docker-compose.yml but read by no code: {unread}"


def test_settings_with_a_real_default_never_receive_an_empty_value():
    """Compose turns an unset ${NAME} or ${NAME:-} into an empty string. Read
    through int() or float(), that crashes the import; read as
    getenv(NAME, <non-empty default>), it silently replaces the default — an
    empty VERIFY_TESTS switches verification off. ${NAME:-} is only safe where
    the code treats empty as unset."""
    sensitive = {name: reads for name, reads in reads_by_name().items()
                 if any(r.numeric or r.default not in (None, "") for r in reads)}
    numeric = {name for name, reads in sensitive.items() if any(r.numeric for r in reads)}
    assert {"MAX_STEPS", "EMBED_TOKEN_LIMIT", "SANDBOX_PIDS_LIMIT", "REPO_MAP_TOKENS"} <= numeric

    problems = sorted({
        f"{service}: {name}: {value!r} can be empty, but "
        + "; ".join(f"{r.where} reads it " + ("through int()/float()" if r.numeric
                                               else f"with default {r.default!r}")
                    for r in sensitive[name])
        for service in ("migrate", "api", "worker")
        for name, value in service_environment(service).items()
        if name in sensitive and can_be_empty(value)
    })
    assert not problems, "use ${NAME:-<code default>}:\n  " + "\n  ".join(problems)


def test_compose_defaults_are_the_code_defaults():
    """With nothing in .env, the containers behave as the code and docs say."""
    reads = reads_by_name()
    mismatched = []
    for name, value in {**service_environment("api"), **service_environment("worker")}.items():
        default = compose_default(value)
        code_defaults = {r.default for r in reads.get(name, ())
                         if r.default not in (None, NONLITERAL)}
        if default is None or len(code_defaults) != 1 or name in INTENTIONAL_DEFAULTS:
            continue
        if default != next(iter(code_defaults)):
            mismatched.append(f"{name}: compose {default!r}, code {next(iter(code_defaults))!r}")
    assert not mismatched, mismatched


def test_every_setting_in_env_example_reaches_compose():
    """.env.example is the operator's list of settings; under compose, each one
    must be referenced by docker-compose.yml or setting it does nothing."""
    names = re.findall(r"^#?\s*([A-Z][A-Z0-9_]*)=", ENV_EXAMPLE.read_text(encoding="utf-8"),
                       flags=re.M)
    text = COMPOSE.read_text(encoding="utf-8")
    unreferenced = [n for n in dict.fromkeys(names)
                    if not re.search(r"\$\{?" + re.escape(n) + r"(?!\w)", text)]
    assert not unreferenced, f".env.example settings docker-compose.yml never passes: {unreferenced}"


def test_a_blank_llm_model_means_the_providers_own_default(monkeypatch, caplog):
    """.env.example promises that a setting left blank falls back to its
    default; for LLM_MODEL that is the provider's own default model. Compose
    used to substitute gemini-3.5-flash, so an Anthropic deployment that left
    LLM_MODEL blank was handed a Gemini id: the provider guard replaced it, but
    logged a warning about a value the operator never set, at every role."""
    from agent.providers import DEFAULT_MODELS, ROLES, resolve_role

    value = service_environment("worker")["LLM_MODEL"]
    m = INTERPOLATION.fullmatch(value)
    assert m and m["name"] == "LLM_MODEL" and m["op"] in (None, ":-"), value
    blank = m["arg"] or ""                # what the worker gets for a blank LLM_MODEL

    for name in ("LLM_FALLBACK_MODEL", *(f"{r.upper()}_{k}" for r in ROLES
                                         for k in ("PROVIDER", "MODEL"))):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_MODEL", blank)
    with caplog.at_level(logging.WARNING, logger="agent.providers"):
        for provider in DEFAULT_MODELS:
            monkeypatch.setenv("LLM_PROVIDER", provider)
            for role in ROLES:
                assert resolve_role(role) == (provider, DEFAULT_MODELS[provider]), (provider, role)
    warnings = [r.getMessage() for r in caplog.records
                if r.name == "agent.providers" and r.levelno >= logging.WARNING]
    assert warnings == [], warnings


def test_unsandboxed_runs_stay_refused_unless_the_operator_opts_in():
    """ALLOW_UNSANDBOXED_RUNS reaches the api (POST /runs) and the worker (the
    host-side runs), and nothing in .env means false."""
    for service in ("api", "worker"):
        value = service_environment(service).get("ALLOW_UNSANDBOXED_RUNS")
        assert value is not None, f"not passed to {service}"
        assert not can_be_empty(value) and compose_default(value) == "false", value
    assert re.search(r"^#?ALLOW_UNSANDBOXED_RUNS=false$",
                     ENV_EXAMPLE.read_text(encoding="utf-8"), flags=re.M)


def test_compose_never_hands_the_worker_a_docker_host():
    """See NOT_PASSED: compose would pass the host shell's value."""
    for service in ("migrate", "api", "worker"):
        assert "DOCKER_HOST" not in service_environment(service), service


# ── tests: the worker image ──────────────────────────────────────────────────

def dockerfile_instructions(path: Path) -> list[tuple[str, str]]:
    """(INSTRUCTION, arguments) pairs, with continuation lines joined the way
    Docker joins them: the trailing backslash is dropped and the next line is
    appended as it is; comment and blank lines inside a continuation are
    skipped."""
    instructions, current = [], None
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        line = raw if current is not None else raw.strip()
        cont = re.search(r"\\[ \t]*$", line)
        if cont:
            current = (current or "") + line[:cont.start()]
            continue
        keyword, _, args = ((current or "") + line).strip().partition(" ")
        instructions.append((keyword.upper(), args.strip()))
        current = None
    return instructions


def test_worker_image_run_steps_are_valid_sh():
    """The image cannot be built here, so at least every RUN step must parse."""
    for keyword, args in dockerfile_instructions(WORKER_DOCKERFILE):
        if keyword == "RUN" and not args.startswith("["):
            proc = subprocess.run(["sh", "-n", "-c", args], capture_output=True, text=True)
            assert proc.returncode == 0, f"{args}\n{proc.stderr}"


def _stub(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


def run_docker_cli_step(tmp_path: Path, *, targetarch: str | None, build_arch: str = "amd64"):
    """Run the image's Docker CLI step with stub curl/tar/dpkg, into tmp_path.
    Returns the finished process and the URL curl was asked for."""
    steps = [args for keyword, args in dockerfile_instructions(WORKER_DOCKERFILE)
             if keyword == "RUN" and "download.docker.com" in args]
    assert len(steps) == 1, steps
    stubs, log = tmp_path / "stubs", tmp_path / "curl.log"
    stubs.mkdir()
    _stub(stubs / "curl", f'for a; do url="$a"; done\necho "$url" >> "{log}"\n')
    _stub(stubs / "tar", 'cat > /dev/null\n'
                         'while [ $# -gt 0 ]; do [ "$1" = -C ] && dir="$2"; shift; done\n'
                         'mkdir -p "$dir" && : > "$dir/docker"\n')
    _stub(stubs / "dpkg", f'[ "$1" = --print-architecture ] && echo {build_arch}\n')
    env = {"PATH": f"{stubs}:/usr/bin:/bin"}
    if targetarch is not None:
        env["TARGETARCH"] = targetarch
    step = steps[0].replace("/usr/local/bin", str(tmp_path / "bin"))
    proc = subprocess.run(["sh", "-c", step], env=env, capture_output=True, text=True, timeout=60)
    return proc, (log.read_text().strip() if log.exists() else "")


@pytest.mark.parametrize("targetarch, build_arch, expected", [
    ("amd64", "amd64", "x86_64"),
    ("arm64", "amd64", "aarch64"),   # BuildKit building for arm64
    (None, "arm64", "aarch64"),      # legacy builder on an arm64 host: no TARGETARCH
    (None, "amd64", "x86_64"),
])
def test_worker_image_downloads_the_docker_cli_for_its_architecture(
        tmp_path, targetarch, build_arch, expected):
    proc, url = run_docker_cli_step(tmp_path, targetarch=targetarch, build_arch=build_arch)
    assert proc.returncode == 0, proc.stderr
    assert f"/linux/static/stable/{expected}/docker-" in url, url


def test_worker_image_refuses_an_architecture_it_has_no_docker_cli_for(tmp_path):
    """Better a failed build than an image whose docker CLI cannot execute."""
    proc, url = run_docker_cli_step(tmp_path, targetarch="riscv64")
    assert proc.returncode != 0 and url == "", (proc.returncode, url)


def test_worker_image_predownloads_the_embedder_where_appuser_reads_it():
    instructions = dockerfile_instructions(WORKER_DOCKERFILE)
    i = next(i for i, (kw, args) in enumerate(instructions)
             if kw == "RUN" and "SentenceTransformer(" in args)

    # The model it downloads is the one agent/retrieval.py loads by default.
    downloaded = re.search(r"SentenceTransformer\('([^']+)'\)", instructions[i][1]).group(1)
    (default,) = {r.default for r in reads_by_name()["EMBED_MODEL"]}
    assert downloaded.split("/")[-1] == default.split("/")[-1]

    # The cache location is pinned before the download. Left to $HOME it would
    # be /root/.cache during the build and /home/appuser/.cache at run time.
    hf_home = None
    for kw, args in instructions[:i]:
        m = re.search(r"(?:^|\s)HF_HOME[= ](\S+)", args) if kw == "ENV" else None
        hf_home = m.group(1) if m else hf_home
    assert hf_home and not hf_home.startswith("/root"), hf_home

    # appuser owns it, so the worker can add models and revisions at run time.
    owner = rf"chown -R appuser(?::appgroup)? (?:\"?\$HF_HOME\"?|{re.escape(hf_home)})"
    assert any(kw == "RUN" and re.search(owner, args) for kw, args in instructions[i:])
    assert [args for kw, args in instructions if kw == "USER"][-1] == "appuser"


def test_worker_image_git_identity_reaches_appuser(tmp_path):
    """`git config --global` writes $HOME/.gitconfig, and a step before
    `USER appuser` runs as root: /root/.gitconfig, which appuser (HOME
    /home/appuser) never reads. Runs the image's git step with the HOME of the
    user it runs as, then asks git as appuser, the system config redirected
    into tmp_path (GIT_CONFIG_SYSTEM)."""
    instructions = dockerfile_instructions(WORKER_DOCKERFILE)
    (i,) = [i for i, (kw, args) in enumerate(instructions)
            if kw == "RUN" and "git config" in args]
    build_user = ([args for kw, args in instructions[:i] if kw == "USER"] or ["root"])[-1]
    assert [args for kw, args in instructions if kw == "USER"][-1] == "appuser"
    homes = {"root": tmp_path / "root", "appuser": tmp_path / "home" / "appuser"}
    for home in homes.values():
        home.mkdir(parents=True)
    env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_SYSTEM": str(tmp_path / "gitconfig"),
           "GIT_CEILING_DIRECTORIES": str(tmp_path)}

    step = subprocess.run(["sh", "-c", instructions[i][1]], cwd=tmp_path,
                          env={**env, "HOME": str(homes[build_user])},
                          capture_output=True, text=True, timeout=60)
    assert step.returncode == 0, step.stderr

    def as_appuser(*args: str) -> str:
        return subprocess.run(["git", "config", *args], cwd=tmp_path,
                              env={**env, "HOME": str(homes["appuser"])},
                              capture_output=True, text=True, timeout=60).stdout.strip()

    # The same name and email that agent/github.py's configure_identity writes
    # into each clone (the agent's own git never reads this system config).
    reads = reads_by_name()
    for key, setting in (("user.name", "GIT_AUTHOR_NAME"), ("user.email", "GIT_AUTHOR_EMAIL")):
        (default,) = {r.default for r in reads[setting]}
        assert as_appuser("--get", key) == default, key
    # Nothing needs it, and safe.directory '*' would turn git's ownership check
    # off for every repository appuser touches.
    assert as_appuser("--get-all", "safe.directory") == ""


def test_worker_socket_access_comes_from_compose_group_add():
    """The image used to try `useradd --groups docker`, which fails because the
    image has no docker group, and then silently created appuser without it.
    Access now comes from group_add, which must not break `docker compose up`
    for anyone who never enables the sandbox."""
    steps = [args for kw, args in dockerfile_instructions(WORKER_DOCKERFILE)
             if kw == "RUN" and "useradd" in args]
    assert len(steps) == 1, steps
    assert steps[0].count("useradd") == 1 and "||" not in steps[0], steps[0]
    assert "--groups docker" not in steps[0]
    gid = re.search(r"groupadd --gid (\d+) appgroup", steps[0]).group(1)
    assert re.search(r"useradd .*--gid appgroup\b", steps[0]), steps[0]   # its primary group

    group_add = compose()["services"]["worker"].get("group_add") or []
    assert len(group_add) == 1, group_add
    m = INTERPOLATION.fullmatch(str(group_add[0]))
    assert m and m["name"] == "DOCKER_GID", group_add
    # Unset, it adds appuser's own primary group: nothing appuser lacks, and
    # nothing aborts. (A host socket owned by that GID is reachable anyway.)
    assert (m["op"], m["arg"]) == (":-", gid), group_add


# ── the worker image: what untrusted code can leave for later runs ───────────
#
# With the sandbox off, the repository's tests run in the worker as appuser,
# the worker's own user. Whatever such code can change and the worker later
# runs or loads carries over into every later run in the same container,
# sandboxed ones included.

def _expand(text: str, env: dict[str, str]) -> str:
    """$NAME and ${NAME} replaced from `env`; unknown names are left as they are."""
    return re.sub(r"\$(?:\{(\w+)\}|(\w+))", lambda m: env.get(m[1] or m[2], m[0]), text)


def dockerfile_env(instructions: list[tuple[str, str]], until: int | None = None) -> dict[str, str]:
    """What the ENV instructions before index `until` set, references to
    earlier values expanded as Docker expands them."""
    env: dict[str, str] = {}
    for keyword, args in instructions[:until]:
        if keyword != "ENV":
            continue
        words = shlex.split(args)
        pairs = ([w.split("=", 1) for w in words] if "=" in words[0]
                 else [(words[0], " ".join(words[1:]))])       # legacy `ENV NAME value`
        for name, value in pairs:
            env[name] = _expand(value, env)
    return env


def shell_commands(script: str) -> list[list[str]]:
    """The simple commands of a shell script as word lists, split at ;, &,
    |, &&, || and parentheses, with quotes honoured."""
    lexer = shlex.shlex(script, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    commands, words = [], []
    for token in lexer:
        if token and set(token) <= set("();|&"):     # an operator, e.g. `)&&`
            if words:
                commands.append(words)
            words = []
        else:
            words.append(token)
    if words:
        commands.append(words)
    return commands


def _operands(words: list[str], workdir: str) -> list[str]:
    """chown/chmod's non-option arguments after the owner or mode, as
    absolute paths."""
    args = [w for w in words[1:] if not w.startswith("-")]
    return [posixpath.normpath(posixpath.join(workdir, a)) for a in args[1:]]


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def test_worker_image_keeps_app_read_only_for_appuser(tmp_path):
    """/app holds the agent's own code, which a restarted worker and the pool
    children it recycles (--max-tasks-per-child) load as they need it.
    appuser used to own it, so code that ran as appuser could rewrite the
    agent for every later run. Now root owns it — no chown to appuser, no COPY
    --chown — and a step after the last COPY into /app drops the group and
    other write bits that COPY carries over from the build context."""
    instructions = dockerfile_instructions(WORKER_DOCKERFILE)
    user, workdir = "root", "/"
    copies, chmods = [], []
    for i, (keyword, args) in enumerate(instructions):
        env = dockerfile_env(instructions, i)
        if keyword == "USER":
            user = args
        elif keyword == "WORKDIR":
            workdir = posixpath.normpath(posixpath.join(workdir, _expand(args, env)))
            # Docker may create a missing WORKDIR as the current USER.
            assert not _under(workdir, "/app") or user == "root", (user, args)
        elif keyword in ("COPY", "ADD"):
            words = shlex.split(args)
            assert not any(w.startswith("--chown") for w in words), args
            if _under(posixpath.normpath(posixpath.join(workdir, words[-1])), "/app"):
                copies.append(i)
        elif keyword == "RUN":
            for words in shell_commands(_expand(args, env)):
                if words[0] == "chown":
                    assert not any(_under(p, "/app") for p in _operands(words, workdir)), \
                        f"gives appuser /app: {args}"
                elif words[0] == "chmod" and any(_under(p, "/app") for p in _operands(words, workdir)):
                    chmods.append((i, user))
    assert copies, "no COPY into /app found; this test lost track of the Dockerfile"

    assert len(chmods) == 1, f"one step must drop the write bits under /app, found {chmods}"
    [(step, step_user)] = chmods
    assert step_user == "root" and step > max(copies), (step, step_user, copies)
    assert [args for kw, args in instructions[step:] if kw == "USER"][-1] == "appuser"

    # Run that step on a tree as permissive as a careless checkout.
    tree = tmp_path / "app"
    (tree / "agent" / "providers").mkdir(parents=True)
    for path, mode in ((tree / "requirements.txt", 0o666), (tree / "agent" / "loop.py", 0o777),
                       (tree / "agent" / "providers" / "base.py", 0o664)):
        path.write_text("x = 1\n")
        path.chmod(mode)
    for directory in (tree, tree / "agent", tree / "agent" / "providers"):
        directory.chmod(0o777)
    command = re.sub(r"(?<![\w/.-])/app(?=[/\s\"']|$)", str(tree), instructions[step][1])
    proc = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    writable = sorted(str(p.relative_to(tmp_path)) for p in [tree, *tree.rglob("*")]
                      if p.stat().st_mode & (stat.S_IWGRP | stat.S_IWOTH))
    assert writable == [], f"still writable by group or others: {writable}"


def _volume_targets(service: str) -> list[str]:
    targets = []
    for volume in compose()["services"][service].get("volumes") or []:
        if isinstance(volume, dict):
            targets.append(volume["target"])
        else:   # short syntax; drop ${...} first, it may contain a colon
            targets.append(re.sub(r"\$\{[^}]*\}", "SRC", str(volume)).split(":")[1])
    return targets


def test_worker_image_gives_the_embedding_cache_a_writable_home_outside_app():
    """The cache's code default, agent/.embedding_cache, is inside /app, which
    appuser can no longer write. The image therefore sets EMBEDDING_CACHE_DIR
    to a directory of appuser's own, and compose's default is that same path:
    a blank ${EMBEDDING_CACHE_DIR:-} would hand the container an empty string,
    which replaces the image's value and brings back the code default."""
    instructions = dockerfile_instructions(WORKER_DOCKERFILE)
    cache = dockerfile_env(instructions).get("EMBEDDING_CACHE_DIR")
    assert cache and posixpath.isabs(cache) and not _under(cache, "/app"), cache

    made = handed_over = False
    user = "root"
    for i, (keyword, args) in enumerate(instructions):
        user = args if keyword == "USER" else user
        if keyword != "RUN":
            continue
        for words in shell_commands(_expand(args, dockerfile_env(instructions, i))):
            if words[0] == "mkdir" and cache in words:
                made = user == "root"
            if words[0] == "chown" and cache in _operands(words, "/"):
                owner = [w for w in words[1:] if not w.startswith("-")][0]
                handed_over = re.fullmatch(r"appuser(?::appgroup)?", owner) is not None
    assert made and handed_over, (made, handed_over)

    value = service_environment("worker")["EMBEDDING_CACHE_DIR"]
    assert not can_be_empty(value) and compose_default(value) == cache, value
    # A mount there would hide the directory the image prepared.
    shadowing = [t for t in _volume_targets("worker") if _under(cache, t)]
    assert shadowing == [], shadowing


def test_compose_never_blanks_a_variable_the_worker_image_sets():
    """Any variable the image sets that compose also passes must keep the
    image's value when .env leaves it blank."""
    image_env = dockerfile_env(dockerfile_instructions(WORKER_DOCKERFILE))
    assert {"HF_HOME", "EMBEDDING_CACHE_DIR", "PYTHONNOUSERSITE", "DOCKER_CONFIG"} <= image_env.keys()
    worker_env = service_environment("worker")
    problems = [f"{name}: compose {worker_env[name]!r}, image {value!r}"
                for name, value in image_env.items() if name in worker_env
                and (can_be_empty(worker_env[name])
                     or (compose_default(worker_env[name]) or worker_env[name]) != value)]
    assert problems == [], problems


def _python_outside_a_venv() -> str | None:
    """An interpreter like the image's, outside any virtualenv: a venv turns
    the user site-packages off by itself, which would hide what is tested."""
    if sys.prefix == sys.base_prefix:
        return sys.executable
    candidate = Path(sys.base_prefix) / "bin" / f"python{sys.version_info[0]}.{sys.version_info[1]}"
    return str(candidate) if candidate.exists() else None


def test_worker_image_turns_off_python_user_site(tmp_path):
    """A .pth file or usercustomize module in ~/.local/lib/python3.X/site-
    packages runs in every new Python process: the worker after a restart, and
    the healthcheck every minute. appuser's home stays writable, so the image
    switches the user site-packages off."""
    image_env = dockerfile_env(dockerfile_instructions(WORKER_DOCKERFILE))
    assert image_env.get("PYTHONNOUSERSITE") == "1", image_env

    python = _python_outside_a_venv()
    if python is None:
        pytest.skip("no interpreter outside a virtualenv to test with")
    home = tmp_path / "home"
    home.mkdir()
    base = {"PATH": "/usr/bin:/bin", "HOME": str(home)}
    site_dir = Path(subprocess.run(
        [python, "-c", "import site; print(site.getusersitepackages())"],
        env=base, capture_output=True, text=True, check=True, timeout=60).stdout.strip())
    site_dir.mkdir(parents=True)
    marker = tmp_path / "planted-code-ran"
    (site_dir / "planted.pth").write_text(f"import pathlib; pathlib.Path({str(marker)!r}).touch()\n")

    subprocess.run([python, "-c", "pass"], env=base, check=True, timeout=60)
    if not marker.exists():
        pytest.skip(f"{python} does not use a user site-packages directory here")
    marker.unlink()

    subprocess.run([python, "-c", "pass"], env={**base, **image_env}, check=True, timeout=60)
    assert not marker.exists(), "code planted in appuser's home ran under the image's environment"


def test_worker_image_keeps_the_docker_cli_config_out_of_appusers_home(tmp_path):
    """The docker CLI reads ~/.docker unless DOCKER_CONFIG says otherwise:
    its contexts choose the daemon the sandbox's commands go to, and its CLI
    plugins can run with them. The image points it at a directory that root
    creates and keeps, holding a valid, empty configuration."""
    instructions = dockerfile_instructions(WORKER_DOCKERFILE)
    image_env = dockerfile_env(instructions)
    config_dir = image_env.get("DOCKER_CONFIG")
    assert config_dir and posixpath.isabs(config_dir), image_env
    writable = ["/home/appuser", "/tmp", "/var/agent/workspaces",
                image_env["HF_HOME"], image_env["EMBEDDING_CACHE_DIR"]]
    assert not any(_under(config_dir, w) for w in writable), config_dir

    steps, user = [], "root"
    for i, (keyword, args) in enumerate(instructions):
        user = args if keyword == "USER" else user
        expanded = _expand(args, dockerfile_env(instructions, i))
        if keyword == "RUN" and config_dir in expanded:
            assert user == "root", args
            assert all(words[0] != "chown" for words in shell_commands(expanded)), args
            steps.append(args)
    assert len(steps) == 1, steps

    target = tmp_path / "docker-cli"
    proc = subprocess.run(["sh", "-c", steps[0]], capture_output=True, text=True, timeout=60,
                          env={"PATH": "/usr/bin:/bin", "DOCKER_CONFIG": str(target)})
    assert proc.returncode == 0, proc.stderr
    assert json.loads((target / "config.json").read_text()) == {}


# ── the worker image: its healthcheck ────────────────────────────────────────

# Stand-ins for what the worker container's environment holds.
DUMMY_SECRETS = {
    "GITHUB_TOKEN": "dummy-ghp-HEALTH-0001",
    "ANTHROPIC_API_KEY": "dummy-anthropic-HEALTH-0002",
    "GEMINI_API_KEY": "dummy-gemini-HEALTH-0003",
    "GITHUB_WEBHOOK_SECRET": "dummy-whsec-HEALTH-0004",
    "AGENT_API_TOKEN": "dummy-api-HEALTH-0005",
    "DATABASE_URL": "postgresql://agent:dummy-db-HEALTH-0006@postgres:5432/auto_swe_agent",
}


def healthcheck_argv() -> list[str]:
    """The image's HEALTHCHECK command. Exec form: Docker runs it as it is,
    with no /bin/sh -c of its own around it."""
    (args,) = [a for kw, a in dockerfile_instructions(WORKER_DOCKERFILE) if kw == "HEALTHCHECK"]
    _, cmd, command = args.partition(" CMD ")
    assert cmd and command.lstrip().startswith("["), args    # exec form
    argv = json.loads(command)      # as Docker parses it; invalid JSON would make it shell form
    assert argv and all(isinstance(a, str) for a in argv), argv
    return argv


@dataclass(frozen=True)
class Installed:
    source: str
    mode: int
    owner: str | None   # install -o; None = the user the step runs as
    group: str | None   # install -g
    user: str           # the USER the step runs as
    step: str           # the RUN step's text


def installed_files() -> dict[str, Installed]:
    """Every file a RUN step of the worker image puts in place with
    `install [-m MODE] [-o OWNER] [-g GROUP] SOURCE DEST`, by destination."""
    files, user = {}, "root"
    for keyword, args in dockerfile_instructions(WORKER_DOCKERFILE):
        user = args if keyword == "USER" else user
        if keyword != "RUN":
            continue
        for words in shell_commands(args):
            if words[0] != "install":
                continue
            options, operands, rest = {}, [], iter(words[1:])
            for word in rest:
                if word in ("-m", "-o", "-g"):
                    options[word] = next(rest)
                else:
                    assert not word.startswith("-"), f"an install option this test does not know: {words}"
                    operands.append(word)
            source, dest = operands
            files[dest] = Installed(source, int(options.get("-m", "755"), 8),
                                    options.get("-o"), options.get("-g"), user, args)
    return files


def make_healthcheck_copies(tmp_path: Path) -> dict[str, str]:
    """Run the image's install step for the files its HEALTHCHECK uses, into
    tmp_path/bin instead of the image's paths. Returns {image path: copy} for
    everything that step installs."""
    files = installed_files()
    steps = {f.step for path, f in files.items() if any(path in arg for arg in healthcheck_argv())}
    assert steps, "the HEALTHCHECK uses no file that the image installs"
    made = {path: f for path, f in files.items() if f.step in steps}
    for f in made.values():
        if not Path(f.source).exists():
            pytest.skip(f"{f.source}, which the image copies for its healthcheck, is not installed here")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    copies = {path: str(bindir / posixpath.basename(path)) for path in made}
    for step in steps:
        assert all(words[0] == "install" for words in shell_commands(step)), step
        for path in sorted(copies, key=len, reverse=True):
            step = step.replace(path, copies[path])
        # Run as root here, an image path left in it would write to this machine.
        assert not any(dest in step for dest in files), step
        proc = subprocess.run(["sh", "-c", step], capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, proc.stderr
    return copies


def local_healthcheck_argv(copies: dict[str, str]) -> list[str]:
    """healthcheck_argv(), with the image's paths replaced by the copies."""
    argv = healthcheck_argv()
    for path in sorted(copies, key=len, reverse=True):
        argv = [arg.replace(path, copies[path]) for arg in argv]
    return argv


def run_healthcheck(tmp_path: Path, celery_body: str, redis_url: str | None = "redis://redis:6379/0"):
    """Run the healthcheck as Docker does, from copies made by the image's
    install step, in an environment holding DUMMY_SECRETS (and REDIS_URL
    unless it is None), with stub sh, celery and grep on PATH that record the
    environment they get. The celery stub also records the environment of
    every process above it, up to this test's own process.

    Returns the finished process and {record name: text}."""
    log, stubs = tmp_path / "log", tmp_path / "stubs"
    log.mkdir()
    stubs.mkdir()
    _stub(stubs / "sh", f'env > "{log}/sh.env"\nexec /bin/sh "$@"\n')
    _stub(stubs / "grep", f'env > "{log}/grep.env"\nexec {shutil.which("grep")} "$@"\n')
    _stub(stubs / "celery", (
        f'env > "{log}/celery.env"\n'
        'p=$PPID\n'
        f'while [ "$p" -gt 1 ] && [ "$p" != {os.getpid()} ]; do\n'
        f"    {{ echo \"== $p\"; tr '\\0' '\\n' < /proc/$p/environ; }} >> \"{log}/above.env\"\n"
        "    p=$(sed -n 's/^PPid:[[:space:]]*//p' /proc/$p/status)\n"
        'done\n' + celery_body))
    env = {"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(tmp_path), "LANG": "C.UTF-8",
           **DUMMY_SECRETS}
    if redis_url is not None:
        env["REDIS_URL"] = redis_url
    proc = subprocess.run(local_healthcheck_argv(make_healthcheck_copies(tmp_path)), env=env,
                          cwd=tmp_path, capture_output=True, text=True, timeout=60)
    return proc, {p.name: p.read_text() for p in log.iterdir()}


def recorded_env(text: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


@pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="needs Linux /proc")
def test_worker_healthcheck_gives_its_processes_no_secrets(tmp_path):
    """Any process running as appuser can read /proc/<pid>/environ of an
    ordinary process of appuser's, such as the probe the check starts every
    minute, which used to inherit the whole container environment. Now the
    probe (sh, celery, grep) and every process above celery hold only what
    celery needs. This looks once env -i has run; the two processes that hold
    the container's environment before that are the next tests' subject."""
    proc, records = run_healthcheck(tmp_path, 'echo "->  celery@worker: OK"\necho "        pong"\n')
    for name, text in sorted(records.items()):
        leaked = sorted(k for k, v in DUMMY_SECRETS.items() if v in text)
        assert leaked == [], f"{name} held {leaked}"
    assert proc.returncode == 0, (proc.returncode, proc.stderr)
    assert {"sh.env", "celery.env", "grep.env", "above.env"} <= records.keys(), sorted(records)

    celery_env = recorded_env(records["celery.env"])
    assert celery_env.get("REDIS_URL") == "redis://redis:6379/0"     # the broker, the one need
    assert celery_env.get("PYTHONNOUSERSITE") == "1"
    assert celery_env.get("PYTHONPATH") == "/app"


def test_worker_healthcheck_hands_the_container_environment_only_to_execute_only_copies():
    """Docker starts the check with the container's whole environment, and
    the processes that run before env -i starts the probe hold all of it.
    They used to be the /bin/sh -c that Docker adds for a shell-form command
    and the stock env, readable through /proc/<pid>/environ by any process of
    appuser's while they ran, about a millisecond: a process polling /proc
    caught one on practically every check. Now Docker runs the image's copy
    of dash itself (exec form), its one command execs the image's copy of
    env, and appuser can run both but read neither. The next test shows what
    that does."""
    argv = healthcheck_argv()
    assert len(argv) == 3 and argv[1] == "-c", argv
    script = argv[2]
    assert "\n" not in script, script
    (words,) = shell_commands(script)           # one simple command, nothing runs before it
    assert words[0] == "exec" and words[2] == "-i", words
    outside = script.replace(f"'{words[-1]}'", "")     # the probe's own script, single-quoted
    assert "$(" not in outside and "`" not in outside, script

    files = installed_files()
    for path, binaries in ((argv[0], {"dash"}), (words[1], {"env"})):
        assert path in files, f"{path}: no RUN step of the image installs it"
        f = files[path]
        assert posixpath.basename(f.source) in binaries, (path, f.source)
        assert f.user == "root" and {f.owner, f.group} <= {None, "root", "0"}, f
        assert f.mode & 0o001 and not f.mode & 0o044, f"{path}: mode {f.mode:o}"   # others: run, not read
        assert not f.mode & 0o6000, f"{path}: mode {f.mode:o}"                     # no set-ID bit
    # Nothing changes them afterwards.
    instructions, workdir = dockerfile_instructions(WORKER_DOCKERFILE), "/"
    for i, (keyword, args) in enumerate(instructions):
        env = dockerfile_env(instructions, i)
        if keyword == "WORKDIR":
            workdir = posixpath.normpath(posixpath.join(workdir, _expand(args, env)))
        elif keyword == "RUN":
            for cmd in shell_commands(_expand(args, env)):
                if cmd[0] in ("chown", "chmod", "chgrp", "setcap"):
                    touched = [posixpath.normpath(posixpath.join(workdir, w))
                               for w in cmd[1:] if not w.startswith("-")]
                    assert not any(_under(path, p) for path in (argv[0], words[1]) for p in touched), args


def read_environ_while_held(exe: str, args: list[str], run_as: dict) -> subprocess.CompletedProcess:
    """Start `exe args` with DUMMY_SECRETS in its environment and its stdout
    on a full pipe, so that it blocks at its first write while it holds them,
    then try to read its /proc/<pid>/environ from a separate process of the
    same user. Returns that attempt."""
    r, w = os.pipe()
    os.set_blocking(w, False)
    for chunk in (b"x" * 4096, b"x"):           # full to the last byte
        try:
            while True:
                os.write(w, chunk)
        except BlockingIOError:
            pass
    os.set_blocking(w, True)
    fd = os.open(exe, os.O_PATH)    # exec'd through /proc/self/fd: run_as may not reach tmp_path
    try:
        proc = subprocess.Popen([f"/proc/self/fd/{fd}", *args], pass_fds=(fd,), cwd="/",
                                env={"PATH": "/usr/bin:/bin", **DUMMY_SECRETS},
                                stdout=w, stderr=subprocess.DEVNULL, **run_as)
    except BaseException:
        os.close(r)
        raise
    finally:
        os.close(w)
        os.close(fd)
    try:
        deadline = time.monotonic() + 60
        while True:     # wait until it runs `exe` (its comm becomes the fd number) and blocks
            text = Path(f"/proc/{proc.pid}/stat").read_text()
            comm, state = text[text.index("(") + 1:text.rindex(")")], text[text.rindex(")") + 2]
            if comm == str(fd) and state == "S":
                break
            assert proc.poll() is None and time.monotonic() < deadline, (comm, state)
            time.sleep(0.01)
        return subprocess.run(["cat", f"/proc/{proc.pid}/environ"], env={"PATH": "/usr/bin:/bin"},
                              cwd="/", capture_output=True, timeout=60, **run_as)
    finally:
        with os.fdopen(r, "rb") as pipe:
            pipe.read()         # let it finish
        proc.wait(timeout=60)


@pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="needs Linux /proc")
def test_worker_healthcheck_copies_hide_the_environment_they_start_with(tmp_path):
    """A process that execs a binary its user may run but not read is made
    non-dumpable by the kernel before its environment can be read: no other
    process of that user can read its /proc/<pid>/environ. The binaries of
    the two processes that get the container's environment, made by the
    image's own install step, are each held mid-run with DUMMY_SECRETS in
    their environment while another process of the same user tries; a
    readable copy of the same binary shows that it would succeed otherwise."""
    if Path("/proc/sys/fs/suid_dumpable").read_text().strip() == "1":
        pytest.skip("fs.suid_dumpable=1 makes every process dumpable here; the image relies on 0 or 2")
    copies = make_healthcheck_copies(tmp_path)
    if os.geteuid() == 0:
        # Root reads any file, so run both sides as an unprivileged user, as
        # appuser runs the root-owned copies in the image.
        run_as = {"user": 65534, "group": 65534, "extra_groups": []}
    else:
        # The owner's read bit would let this user read its own copies; in
        # the image root owns them and appuser has only the execute bit.
        run_as = {}
        for copy in copies.values():
            os.chmod(copy, 0o111)
    readable = tmp_path / "readable"
    readable.mkdir()
    sources = {path: f.source for path, f in installed_files().items() if path in copies}
    # The two processes that hold the container's environment: what Docker
    # starts, and what its one command execs.
    argv = healthcheck_argv()
    (words,) = shell_commands(argv[2])
    # Each blocks writing to stdout: the shell copy in its printf builtin, the
    # env copy printing its environment.
    for path, args in ((argv[0], ["-c", "printf x"]), (words[1], [])):
        assert path in copies, f"{path} is not one of the image's copies"
        control = readable / posixpath.basename(path)
        shutil.copy(sources[path], control)
        control.chmod(0o755)
        try:
            seen = read_environ_while_held(str(control), args, run_as)
        except PermissionError as exc:      # no CAP_SETUID in this container
            pytest.skip(f"cannot switch to an unprivileged user here: {exc}")
        if DUMMY_SECRETS["GITHUB_TOKEN"].encode() not in seen.stdout:
            pytest.skip(f"no process can read another one's environ here: {seen.stderr!r}")
        attempt = read_environ_while_held(copies[path], args, run_as)
        leaked = sorted(k for k, v in DUMMY_SECRETS.items() if v.encode() in attempt.stdout)
        assert leaked == [] and attempt.returncode != 0, (path, leaked, attempt.stderr)


def test_worker_healthcheck_without_redis_url_uses_the_workers_default(tmp_path):
    """A container with no REDIS_URL runs its worker on the code default. The
    probe must not get an empty REDIS_URL instead, which would point it at
    another broker than the worker's."""
    proc, records = run_healthcheck(tmp_path, 'echo "        pong"\n', redis_url=None)
    assert proc.returncode == 0, proc.stderr
    assert "REDIS_URL" not in recorded_env(records["celery.env"])


@pytest.mark.parametrize("celery_body", [
    "exit 69\n",                                                    # no worker replied
    'echo "Error: No nodes replied within time constraint"\nexit 69\n',
])
def test_worker_healthcheck_reports_unhealthy_without_a_pong(tmp_path, celery_body):
    proc, _ = run_healthcheck(tmp_path, celery_body)
    assert proc.returncode == 1, (proc.returncode, proc.stderr)


def test_worker_healthcheck_environment_is_enough_for_celery(tmp_path):
    """The real `celery inspect ping`, in exactly the healthcheck's environment
    and from a copy of what the image puts in /app (no .env), loads the app
    and asks the broker: an in-memory one, where no worker answers."""
    real = Path(sys.executable).with_name("celery")
    if not real.exists():
        pytest.skip("celery is not installed next to this interpreter")
    app = tmp_path / "app"
    for package in ("agent", "workers", "db", "app"):
        shutil.copytree(ROOT / package, app / package, ignore=shutil.ignore_patterns("__pycache__"))
    stubs, log = tmp_path / "stubs", tmp_path / "celery.stderr"
    stubs.mkdir()
    # Only ever against the in-memory broker: without REDIS_URL the probe would
    # try redis://localhost:6379, which may be a real Redis on this machine.
    _stub(stubs / "celery",
          '[ "$REDIS_URL" = memory:// ] || '
          f'{{ echo "the probe got REDIS_URL=$REDIS_URL" >>"{log}"; exit 99; }}\n'
          f'exec {real} "$@" 2>>"{log}"\n')

    argv = local_healthcheck_argv(make_healthcheck_copies(tmp_path))
    assert "--timeout 5" in argv[-1], argv
    argv[-1] = argv[-1].replace("--timeout 5", "--timeout 1")   # nobody will reply; wait 1 s, not 5
    env = {"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(tmp_path), "LANG": "C.UTF-8",
           "REDIS_URL": "memory://", **DUMMY_SECRETS}
    proc = subprocess.run(argv, env=env, cwd=app, capture_output=True, text=True, timeout=120)
    stderr = log.read_text() if log.exists() else ""
    assert proc.returncode == 1, (proc.returncode, stderr)
    assert "No nodes replied" in stderr and "Traceback" not in stderr, stderr
