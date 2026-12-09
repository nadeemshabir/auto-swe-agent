"""
agent/envscrub.py
Secret-free copies of the worker's environment, for the processes it starts.

The worker's environment holds every credential it has: GITHUB_TOKEN, the LLM
API keys, GITHUB_WEBHOOK_SECRET, AGENT_API_TOKEN, DATABASE_URL. A child process
inherits all of it unless it is handed something else, and an exec'd child is
dumpable again, so code running as the same user can read it from
/proc/<pid>/environ for as long as the child lives (workers.make_non_dumpable
protects only the worker's own processes). Three kinds of children get a
scrubbed copy instead:

  • host-side test runs (agent/loop.py): the target repo's own code, which
    must never see the agent's credentials;
  • host-side git (agent/github.py): a git process, and anything git starts,
    then carries no secret except the GitHub credential header that clone,
    ls-remote and push are given on purpose (github._auth_env);
  • the docker CLI (agent/sandbox.py, _docker_env): docker_available() and
    every command a Sandbox runs (docker, and the chmod that makes the
    workspace writable), with DOCKER_* kept, as the CLI needs none of the
    worker's credentials.

The rules are a denylist by exact name AND by substring pattern, because .env
files grow: an operator who adds MY_NEW_SERVICE_TOKEN should not need to find
this list. Standard library only.
"""

from __future__ import annotations

import os

SECRET_ENV_EXACT = frozenset({
    "GITHUB_TOKEN", "ANTHROPIC_API_KEY", "GEMINI_API_KEY",
    "GITHUB_WEBHOOK_SECRET", "AGENT_API_TOKEN",
    "DATABASE_URL", "REDIS_URL",
})
SECRET_ENV_PATTERNS = ("TOKEN", "SECRET", "KEY", "PASSWORD", "PASSWD",
                       "CREDENTIAL", "PRIVATE")

# Names that match a pattern but are not secrets and are commonly load-bearing
# for test runs (e.g. ANSIBLE_SSH_RETRIES would NOT be here; keep this short).
SECRET_ENV_ALLOW = frozenset({"PYTHONDONTWRITEBYTECODE", "SSH_AUTH_SOCK"})


def scrubbed_env(keep_prefixes: tuple[str, ...] = ()) -> dict[str, str]:
    """A copy of os.environ with every secret-looking variable removed.

    PATH, HOME, locale and the rest pass through untouched — tests and git
    need those. A name in SECRET_ENV_ALLOW always passes and a name in
    SECRET_ENV_EXACT never does. A name that starts with one of
    `keep_prefixes` passes even when it matches a pattern: agent/github.py
    keeps "GIT_", because git's own settings must survive (GIT_CONFIG_KEY_<n>
    contains "KEY"), and agent/sandbox.py keeps "DOCKER_", the settings that
    choose and reach the daemon.
    """
    out = {}
    for name, value in os.environ.items():
        if name in SECRET_ENV_ALLOW:
            out[name] = value
            continue
        if name in SECRET_ENV_EXACT:
            continue
        if keep_prefixes and name.startswith(keep_prefixes):
            out[name] = value
            continue
        upper = name.upper()
        if any(p in upper for p in SECRET_ENV_PATTERNS):
            continue
        out[name] = value
    return out
