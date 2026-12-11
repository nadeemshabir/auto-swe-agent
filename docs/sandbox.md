# The Execution Sandbox (`sandbox.py`)

This document explains `agent/sandbox.py`: the one place the autonomous agent lets **untrusted code** run.

Nothing else the agent does executes the repository's code — reading files, editing files, and searching code (semantic and text) all happen host-side against a checked-out workspace, and the LLM is called from the worker process. Those tools refuse any path that leads outside the workspace or into git metadata, check the file they actually opened, and skip symlinked files when they search (see [loop.md](loop.md), under *The Tools*); host-side git is hardened against what the tests leave in the workspace ([Host-side git](#host-side-git)). The dangerous act is **running the repository's own test suite**, because that executes code we did not write and cannot trust. The sandbox exists to make that act safe.

## The core idea: model host-side, code sandbox-side

A repo's tests could try to read your secrets, phone home, delete files, or mine crypto. So, with the sandbox enabled, the agent never runs them in its own environment. Instead:

- The **LLM runs on the host** (it needs the API key and network).
- The **untrusted code runs in a throwaway Docker container** with no network, no secrets, a read-only root filesystem, resource caps, and a hard time limit, and is frozen whenever it is not running a command.

Inverting this — running the whole agent inside the container — would force an impossible choice: either deny the model the network it needs, or give the untrusted sandbox the network we are trying to withhold. Keeping the loop host-side and pushing *only execution* into the container gives isolation without crippling the model.

The sandbox is opt-in (`USE_SANDBOX` for the service, `--sandbox` for the CLI). Without it the service runs in *trusted mode*: the tests run in the worker, as the worker's user ([Host-side runs](#host-side-runs-sandbox-off)). What each mode does and does not protect against is under [Security model](#security-model).

---

## What the sandbox guarantees

Every one of these is enforced on the container at launch (`Sandbox._run_args`), except the wall-clock kill, which applies to each command (`Sandbox._exec_raw`), and the freeze between commands (`Sandbox.exec`):

| Guarantee | How | Why |
|---|---|---|
| **No network** | `--network none` | Untrusted code can't reach the internet or the other services (Redis, Postgres, the API). |
| **Read-only root FS** | `--read-only` | The container's own filesystem is immutable; the host is reachable only through the workspace mount below. |
| **Writable workspace only** | `-v <ws>:/work:rw`, `--workdir /work` | The one exception — the run's own checkout, so tests can write caches/artifacts. |
| **`.git` masked** | read-only `--tmpfs /work/.git:ro`, added only when `.git` is a directory | Untrusted code must not plant `.git/hooks/*` or settings in `.git/config` that host-side git would *execute* later (sandbox→host escape). [Host-side git](#host-side-git) covers the other layers. |
| **Scratch space** | `--tmpfs /tmp:rw,exec,size=<SANDBOX_TMPFS_SIZE>` | A small writable `/tmp` (needed because the root FS is read-only). |
| **Non-root** | `--user <uid:gid>` | Even if code escapes the process, it isn't root inside the container. |
| **No capabilities** | `--cap-drop ALL` + `--security-opt no-new-privileges` | Removes Linux capabilities and blocks privilege re-escalation. |
| **Resource caps** | `--pids-limit`, `--memory`, `--cpus` | Stops fork bombs, OOM, and CPU exhaustion. |
| **Wall-clock kill** | in-container `timeout` + outer backstop | No infinite loops; a runaway command is killed. |
| **Frozen between commands** | `docker pause` after each command, `docker unpause` before the next | Nothing a test leaves running can touch the workspace while the host reads, stages or commits it. |
| **No secrets** | `--env HOME=/tmp` and `--env PYTHONDONTWRITEBYTECODE=1`, nothing else | The container gets none of the worker's environment, only a writable home and the switch that keeps Python from writing `.pyc` files into the workspace (plus the image's own `ENV`); `docker exec` adds nothing. |

The `python -m agent.sandbox` self-test checks these live against a running daemon ([What the self-test checks](#what-the-self-test-checks)).

---

## Lifecycle: one container per run, reused

Starting a container image costs a second or two, and a single agent run may call `run_tests` many times. So the sandbox is **started once per run and reused**:

```
docker run -d --rm ... sleep infinity   # start once
docker unpause <container>              # before each command, if paused
docker exec <container> ... <cmd>       # dispatch each test run
docker pause <container>                # after each command, whatever happened
docker rm -f <container>                # destroy at the end of the run
```

`Sandbox` is a context manager, so the common pattern is:

```python
from agent.sandbox import Sandbox

with Sandbox(workspace) as sb:
    print(sb.run_tests())            # "exit code: 0\n..."
    print(sb.run_tests("tests/test_api.py"))
# container is force-removed on exit, even if an exception was raised
```

### Frozen between commands

A process a test starts in the background keeps running after `docker exec` returns, in the container and against the bind-mounted workspace. Between commands the host works on that same workspace: the Coder's file tools read and write it, and the orchestrator stages, diffs, commits and pushes it. So `exec()` pauses the container after every command (`docker pause` freezes every process in its cgroup; the daemon needs cgroup freezer support, which rootful Docker and any daemon on cgroup v2 have) and unpauses it just before the next one.

If the container cannot be paused, or unpaused before the next command, it is killed instead (`docker kill`, then `docker rm -f` if that fails; Docker answering that there is no such container, or that it is not running, counts as stopped), and the next command starts a fresh one. If Docker can neither pause nor stop it, `exec()` raises `SandboxError` and keeps the container on record, so `close()` still runs `rm -f` on it.

`start()` leaves the container running: so far only the image's own code has run in it (`sleep` and a probe). Before host-side git works on the workspace, the orchestrator calls `Sandbox.ensure_frozen()`, which asks Docker to pause the container again (already paused counts as success) and raises `SandboxError` if it may still be running. `run_issue` calls it before each diff capture for the Reviewer, before undoing an unfinished Coder re-run, and before `submit_changes()`. If it raises, the run ends as `sandbox_error` (`sandbox could not be stopped: …`): nothing is staged, committed or pushed, no final comment is posted on the issue, and the run's cleanup tries `rm -f` again.

## The wall-clock kill, in two layers

Timeouts are enforced twice, on purpose:

1. **In-container** (`timeout --signal=KILL <t>s ...`): kills *just the offending process* and leaves the container alive, so the run can keep using it. This is the normal path (the image ships coreutils' `timeout`; `start()` probes for it).
2. **Outer backstop** (subprocess timeout on the `docker exec` client, set to the command's timeout + 15 s): if the client itself hangs, the whole container is killed and the command comes back as exit 124. This is the safety net. The next command then starts a fresh container transparently (`Sandbox.exec`), so one runaway test doesn't strand later `run_tests` calls in the same run.

A command counts as timed out (`ExecResult(timed_out=True)`, which `format()` renders with a `TIMED OUT —` prefix) only when its time limit ended it: the outer backstop fired, or it exited 124 or 137 after running for the full limit in an image that has coreutils `timeout`. A command the kernel killed sooner, for example the OOM killer under `--memory`, also exits 137, and counts as an ordinary failure. `run_test_suite` (the orchestrator's baseline and verification runs) maps a timed-out run to `-1`, no result: a baseline that timed out leaves nothing to compare against, and a verification run that timed out gets the verdict `error`. An early 137 stays 137, a failed suite (`failed_regression` after a green baseline, `failed_preexisting` after a red one).

Everything the docker CLI prints, above all a test run's output, which the repository's code chooses, is decoded in the locale's encoding (UTF-8 in the worker image) with undecodable bytes replaced by U+FFFD. A stray byte therefore never turns a failed suite into a crash: the Coder still gets the output, and `run_test_suite` the real exit code.

---

## How it plugs into the loop

The loop was written for this swap from day one. `agent/loop.py`'s `run_tests` tool has always returned the string shape `"exit code: N\n<output>"`; `Sandbox.run_tests()` returns exactly the same shape. Wiring is a single optional argument:

```python
# host execution (default; trusted repos)
tools = default_tools(workspace)

# sandboxed execution (untrusted repos)
tools = default_tools(workspace, sandbox=my_sandbox)
```

`ReActAgent(..., sandbox=my_sandbox)` threads it through, and the CLI exposes it:

```bash
python -m agent.loop "Fix ..." --workspace /repo --auto-index --sandbox
# override the image for one run:
python -m agent.loop "Fix ..." --workspace /repo --sandbox --sandbox-image auto-swe-sandbox:latest
```

The `--sandbox` flag makes the CLI check `docker_available()` (erroring out if the daemon is down), start one `Sandbox` for the whole run, and tear it down in a `finally`; `--sandbox-image` overrides `SANDBOX_IMAGE` just for that run. Only `run_tests` is routed into the container. `retrieve_context`, `search_code`, `read_file`, `edit_file`, and `list_dir` stay host-side against the workspace — they don't execute repo code, so they don't need isolation, and nothing in the container runs while they work ([Frozen between commands](#frozen-between-commands)). If the sandbox or daemon fails, that surfaces to the model as a normal recoverable tool error (`ToolError`), so the model can adapt rather than crashing the run.

**In the service**, `USE_SANDBOX` (read by `app/main.py` at start) decides whether a run uses the sandbox: every webhook run, and every `POST /runs` that does not say otherwise. `POST /runs` can turn it on for one run with `"use_sandbox": true`; turning it off for one run while `USE_SANDBOX` is on is refused with 400 unless the server sets `ALLOW_UNSANDBOXED_RUNS=true`. `workers/tasks.py` starts the `Sandbox` right after the clone and the branch (`run_issue` step 3b), before indexing, the baseline and the Planner. The baseline, the Coder's `run_tests` and the verification runs all go through it (`agent.loop.run_test_suite(..., sandbox=...)`), and it is closed in the run's `finally`. If the daemon is unreachable or the container won't start, the run ends there as `sandbox_error`: no test has run, no model has been called, and nothing falls back to the host.

## Path confinement

`run_tests` accepts an optional target (a file/dir/node id to narrow the run). `Sandbox._container_path` resolves it and refuses anything that escapes the workspace root before translating it to its `/work/...` path inside the container — the same guard the loop applies host-side, so a malicious target string can't point pytest outside the mounted workspace.

## Host-side runs (sandbox off)

With the sandbox off — the default — `run_tests` runs pytest directly on the host: in the worker container under docker-compose, or wherever the CLI runs. Every host-side run, the Coder's `run_tests`, the orchestrator's `run_test_suite` and the eval harness's hidden tests alike, goes through `_run_host_tests()` in `agent/loop.py`:

- **A scrubbed environment.** The agent's credentials — `GITHUB_TOKEN`, the LLM API keys, `GITHUB_WEBHOOK_SECRET`, `AGENT_API_TOKEN`, the database and Redis URLs, and anything whose name contains `TOKEN`, `SECRET`, `KEY`, `PASSWORD`, `PASSWD`, `CREDENTIAL` or `PRIVATE` — are removed before the repo's code starts (`agent/envscrub.py`; [loop.md](loop.md) has the details).
- **A session of its own.** pytest starts in a new session, and when the run ends — normally, by its timeout, or through an exception such as Celery's soft time limit — its whole process group is killed, so nothing the tests started in the background outlives the run in that group. A run returns once pytest exits, even if a background process still holds its output pipes: the group is killed then, and if a process outside it holds them, the run waits at most 5 s more (`HOST_TESTS_DRAIN_S`).
- **Lenient output.** It is decoded as UTF-8, invalid bytes replaced.

That keeps the credentials out of the test process's own environment and ends what it leaves running in its process group, nothing more: the tests still run as the worker's user, with its network and filesystem ([Trusted mode: what remains](#trusted-mode-what-remains)). Keep the sandbox off only for repositories you trust; the setup for anything else is under [Running code you don't trust](#running-code-you-dont-trust).

## Under docker-compose: the workspace mount

`docker-compose.yml` gives the worker the host's Docker socket, so a sandbox container is a **sibling** of the worker, not a child: the host daemon creates it and resolves its `-v <workspace>:/work` source **on the host filesystem**. The worker therefore keeps its workspaces in a same-path host bind mount, `${WORKSPACES_HOST_DIR:-/var/agent/workspaces}:/var/agent/workspaces`, not a named volume. With a named volume, `/var/agent/workspaces/<run>/repo` would not exist on the host: Docker would create an empty directory there, and with `USE_SANDBOX=true` pytest would run against nothing.

The worker hands the daemon its own path (under `WORKSPACE_ROOT`, which `docker-compose.yml` fixes at `/var/agent/workspaces`), so the host path must be identical: leave `WORKSPACES_HOST_DIR` at its default when the sandbox is on. The directory must also be writable by the worker's non-root user; see [deployment.md](deployment.md) §7.

---

## Security model

The code to guard against is the target repository's own: its test suite, which the agent runs, and the code the Coder writes, steered by the issue text, which those tests import. The service runs in one of two modes:

- **Sandbox mode** (`USE_SANDBOX=true`): every test run happens in the container. This is the setting for repositories you did not write.
- **Trusted mode** (`USE_SANDBOX=false`, the docker-compose default): the tests run in the worker, as the worker's user. The measures below keep the worker's credentials out of their direct reach and clean up after them, but they are defence in depth, not a boundary. Trusted mode is for repositories you trust.

### What runs where

| Test run | Sandbox off (trusted mode, the default) | Sandbox on |
|---|---|---|
| The orchestrator's **baseline** run, before the Planner | host | container |
| The Coder's `run_tests` tool | host | container |
| The orchestrator's **verification** runs, once the Coder has completed and after each completed review-round re-run | host | container |

"Host" is the worker container under docker-compose, or the machine the CLI runs on; every host-side run goes through `_run_host_tests()` ([above](#host-side-runs-sandbox-off)). Both orchestrator runs happen only while `VERIFY_TESTS` is on (the default). The CLI has no baseline or verification runs, so `--sandbox` puts all of its test runs in the container. `eval/harness.py` has no sandbox option: the Coder's test runs, the harness's own baseline and verification runs and the hidden tests all run on the host through `_run_host_tests()`, and the harness does not refuse to run next to a Docker daemon as `run_issue` does ([evaluation.md](evaluation.md)).

### Sandbox mode

The container's flags are listed under [What the sandbox guarantees](#what-the-sandbox-guarantees) and its limits under [Configuration](#configuration-env). Beyond them:

- **Its environment.** The container gets `HOME=/tmp`, `PYTHONDONTWRITEBYTECODE=1` and its image's own `ENV`, nothing from the worker. The docker CLI that the worker runs (`docker_available()`, every `Sandbox` command, and the workspace `chmod`) gets a scrubbed copy of the worker's environment (`_docker_env()`, the `agent/envscrub.py` rules): `PATH`, `HOME`, the proxy variables, `SSH_AUTH_SOCK` and every `DOCKER_*` variable pass, nothing named like a secret does. A `DOCKER_*` variable passes whatever its name, and an exec'd docker CLI can be read through `/proc/<pid>/environ` by any process of the worker's user, so keep no secret in one.
- **Frozen while the host works.** The container is paused whenever no command runs in it, and `run_issue` checks with `ensure_frozen()` before every host-side git step that stages the workspace; a container that can be neither frozen nor stopped ends the run as `sandbox_error` before anything is committed ([Frozen between commands](#frozen-between-commands)).
- **Hardened host-side work.** What the container wrote is read on the host by the Coder's file tools, which check the file they actually opened, and by the indexers, which skip symlinks and special files; host-side git removes nested repositories and runs nothing that the workspace configures ([Host-side git](#host-side-git)).

What the sandbox does not cover:

- **The host kernel.** Plain Docker shares it with the container. For hostile code, the upgrade path is a stronger runtime such as gVisor or Kata ([Design notes](#design-notes--upgrade-path)).
- **The Docker daemon.** The worker needs its socket to start the containers, and that socket is root on the host ([The Docker socket](#the-docker-socket)).
- **The workspace.** It is mounted writable, so files the tests create or change are committed with the agent's edits (`git add -A`), except bytecode and test caches, which the clone ignores ([github.md](github.md#ignore_run_artifacts--what-running-the-code-writes-stays-out-of-the-pr)). The Reviewer's diff is taken after each verification run, so it shows them, and so does the PR; the agent opens PRs and never merges them.
- **The model's input.** Issue text and repository content can try to steer the model. The code it writes runs only in the container and its file tools cannot touch `.git`, but whatever it writes into the workspace goes into the PR. The budget caps bound what one run can spend, though webhook-triggered runs are not rate limited ([deployment.md](deployment.md) §6.2).

### Trusted mode: what is still protected

With the sandbox off, the repository's tests run in the worker as its user (`appuser`, uid 1001, under docker-compose; whoever runs the CLI otherwise). Against them:

- **Scrubbed environments.** Three kinds of child process get a copy of the worker's environment with the secrets removed (`agent/envscrub.py`): host-side test runs, host-side git (`GIT_*` variables kept) and the docker CLI (`DOCKER_*` kept). Removed are `GITHUB_TOKEN`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `GITHUB_WEBHOOK_SECRET`, `AGENT_API_TOKEN`, `DATABASE_URL`, `REDIS_URL`, and any name containing `TOKEN`, `SECRET`, `KEY`, `PASSWORD`, `PASSWD`, `CREDENTIAL` or `PRIVATE`; `SSH_AUTH_SOCK` and `PYTHONDONTWRITEBYTECODE` always pass. Of the worker's credentials, a child carries only the GitHub token, as an `Authorization` header in `GIT_CONFIG_VALUE_<n>`, given to `git clone`, `ls-remote` and `push` for as long as they run (`_auth_env()` in `agent/github.py`).
- **A non-dumpable worker.** The Celery worker's main process and its pool children call `prctl(PR_SET_DUMPABLE, 0)` (`workers/__init__.py`), so other processes of the same user cannot read their `/proc/<pid>/environ`, memory or file descriptors, and they leave no core dumps. While the worker runs as a non-root user, the kernel also makes its own `/proc/self/environ`, `mem` and `auxv` root-owned, so it cannot be made to read its own secrets either; the file tools refuse procfs anyway. Exec'd children are dumpable again, which is why they get the scrubbed environments above. Docker starts the `celery inspect ping` healthcheck with the container's full environment, but from execute-only copies of `dash` and `env`, so the kernel makes that process non-dumpable as long as the host's `fs.suid_dumpable` is 0 or 2, and the probe it starts gets only `PATH`, `HOME`, `LANG`, `PYTHONNOUSERSITE`, `PYTHONPATH` and `REDIS_URL` (`docker/worker.Dockerfile`). `python -m agent.loop` and the eval harness do not set the flag.
- **Test runs end with their processes.** Each host-side run gets a session of its own, and its process group is killed when the run ends ([Host-side runs](#host-side-runs-sandbox-off)).
- **The Coder's file tools check the file they opened.** `read_file`, `edit_file` and `search_code` refuse a path outside the workspace or at or under a `.git` directory (any letter case, nested, or through a symlink). They then open the file without following a symlink in its last component and without blocking, and check what they got: a regular file (for a new file, a directory to create it in) whose real path is inside the workspace, outside any `.git` and not on procfs. A symlink swapped in after the path check, a FIFO, or a `/proc` file is refused (`path 'X' changed while it was being read` or `… is in /proc, which the tools never read or write`), and `search_code` skips it; details in [loop.md](loop.md).
- **The token's git commands never read the workspace's config.** `clone` runs before any repository code does, and `ls-remote` and `push` run in a fresh bare repository in a private temporary directory, filled from the workspace by a fetch that carries no credential. A command that carries the token may use only the remote URL's own transport (`GIT_ALLOW_PROTOCOL`, `https` in production), so no URL rewrite can move it to ssh, a local repository or a remote helper ([github.md](github.md)).
- **Hardened host-side git**: no hooks, fsmonitor, `ext::` transport, user-level attributes or ignore files, system or global config, or replace refs, and nested `.git` entries removed before staging ([Host-side git](#host-side-git)).
- **No runs next to a Docker daemon.** The service refuses a run without the sandbox before the clone, as `sandbox_required`, while the worker can reach a Docker daemon, unless `ALLOW_UNSANDBOXED_RUNS=true` ([The Docker socket](#the-docker-socket)). The CLI and the eval harness do not check.
- **The worker checks the allowlist too.** A task for a repository outside `AGENT_REPO_ALLOWLIST` ends as `repo_not_allowed` before the issue fetch, the clone or any model call, also when it reached Redis without the API.
- **The PR says when something changed behind the review.** Just before the commit, the staged workspace is compared with the tree whose diff the Reviewer last read, and the agent's branch with the commit it was created at. A difference is named in the PR body ("This PR holds changes nobody reviewed", "This PR holds commits nobody reviewed"). That is detection, not a guarantee: the workspace and the branch can still change between the checks and the push.
- **The worker image** keeps the agent's code (`/app`) root-owned and read-only for `appuser`, turns off Python's user site-packages (`PYTHONNOUSERSITE=1`), and points the docker CLI at an empty root-owned configuration (`DOCKER_CONFIG=/etc/docker-cli`) instead of `~/.docker` ([deployment.md](deployment.md) §4.6).

### Trusted mode: what remains

- **Whatever the worker's user can reach.** Test code can read and write the files `appuser` can: its home, `/tmp`, and other runs' workspaces under `WORKSPACE_ROOT` (the compose worker runs two at a time by default).
- **The network.** The internet, and under docker-compose the other services on `agent_net`. Redis has no password and holds the Celery queue: test code can enqueue runs for any issue of an allowlisted repository and spend the LLM budget, since the worker's allowlist check does not authenticate the queue. (A Redis password would also need the healthcheck changed: it puts `REDIS_URL` on a command line that any process can read, for a moment.) Postgres, with every run's record, has a password fixed in `docker-compose.yml`, so test code can read and change those records, and the API's read endpoints (`GET /runs`) take no token. Scrubbing `REDIS_URL` and `DATABASE_URL` hides neither service.
- **Processes that leave the test run's session.** A process that calls `setsid` or `setpgid`, or daemonizes with a double fork, is not in the group that gets killed; nor are a run's processes when Celery's hard time limit kills the pool process. Such a process keeps running as `appuser`. It can keep changing the workspace (the file tools refuse its swaps), commit to the agent's branch, read the token header from `/proc/<pid>/environ` of `git clone`, `ls-remote` and `push` while they run, and write the temporary push repository's config (mode 0700 keeps out other users only), for example an `http.proxy` that the push then sends its header through. `GIT_ALLOW_PROTOCOL` stops only a switch to another transport. The tests of a concurrent run in the same worker (two at a time under docker-compose by default) run as `appuser` too, and can do the same to this run for as long as they last, without leaving their session.
- **The workspace's `.git`.** Test code can write it like any other file: commit to or move the agent's branch, add replace refs, or set a filter driver that host-side git then runs, as `appuser`. The checks before the commit name what they find in the PR, but the reviewed diff is not guaranteed to be what is pushed ([Host-side git](#host-side-git)).
- **The indexers read by path.** The semantic indexer, the chunker and the repo map (`agent/retrieval.py`, `agent/languages.py`, `agent/repomap.py`) skip symlinks and special files while they walk, but then open each file by path, unlike the Coder's file tools; `list_dir` lists by path too. Only code running beside them, a process that escaped a test run's process group or the tests of a concurrent run, could swap a file under them, and that code could read the same files itself.
- **Persistence.** What a run changes in the container outlives it: `appuser`'s home (shell startup files, a global git config that the agent's own git never reads but later repositories' tests do), `/tmp`, the Hugging Face cache in `/opt/hf-cache`, the embedding cache, and any process it left running. **After untrusted code has run without the sandbox, recreate the worker** before trusting it again: `docker compose up -d --force-recreate worker`.
- **An operator's shell.** A `docker exec` shell in the worker gets the container's full environment, every secret included, and is an ordinary process: same-user code can read its environment while it is open.
- **The CLI.** `python -m agent.loop` loads the `.env` in the agent's checkout and is not made non-dumpable, so host-side tests can read its environment as well as that file. `SSH_AUTH_SOCK` passes, so a test it starts from a shell with an SSH agent can use that agent.
- **Zombies, and why there is no init.** Processes killed with a test run's group are reparented to PID 1, the Celery main process, and may stay as zombies: inert, but they count against the container's process limits. Do not add `init: true` to the worker service to reap them: PID 1 would then be Docker's init, started with the container's full environment and not made non-dumpable, so any process of the same user could read every secret from `/proc/1/environ`. Recreating the worker clears them.

### The Docker socket

`docker-compose.yml` mounts the host's `/var/run/docker.sock` into the worker so that `agent/sandbox.py` can start sandbox containers through it. Whoever can use that socket can start a privileged container with the host's filesystem mounted, so access to it amounts to root on the host. The sandbox containers never get the socket.

The worker's `appuser` can use the socket only once compose adds the group that owns it (`group_add: ${DOCKER_GID:-1001}`): set `DOCKER_GID` to the output of `stat -c %g /var/run/docker.sock` on the host, and only together with `USE_SANDBOX=true` ([deployment.md](deployment.md) §6.4). Unset, compose adds GID 1001, `appuser`'s own group, which grants nothing new — unless the host's socket happens to be owned by GID 1001 (a docker group made with a plain `groupadd docker` on a host whose first user has 1000 can get that GID). The worker then reaches the socket without `DOCKER_GID`, and with the sandbox off every run is refused.

Two checks keep the repository's code away from a reachable daemon:

- `run_issue` refuses a run without the sandbox while the worker can reach a Docker daemon — it can read and write `/var/run/docker.sock`, or `DOCKER_HOST` is set (compose never passes it) — and ends it before the clone as `sandbox_required`, with one comment on the issue. That covers webhook runs with `USE_SANDBOX=false`, `POST /runs` opt-outs, and tasks put on Redis directly.
- `app/main.py` refuses `POST /runs` with `"use_sandbox": false` with 400 while `USE_SANDBOX` is on.

`ALLOW_UNSANDBOXED_RUNS=true` (default `false`, read by the api and the worker at start) lifts both. Leave it off: with it, the repository's tests, and the code the Coder wrote, run in the worker next to the socket, so within reach of root on the host and every credential the worker holds, and what they leave behind stays until the worker is recreated.

Isolating the socket is an open question, listed with the open questions under *What's next* in the [README](../README.md#whats-next). The options:

- **A socket proxy** that passes only the commands `agent/sandbox.py` issues: `docker version`, `run`, `exec`, `pause`, `unpause`, `kill` and `rm`. Allowing commands is not enough on its own, because `run` also accepts `--privileged` and any host mount: the proxy has to hold `run` to the options `Sandbox._run_args()` uses, with the bind mount under `WORKSPACE_ROOT`, and limit the other commands to the sandbox's own `aswe-sbx-*` containers.
- **A rootless Docker daemon**, which runs the daemon and its containers as an unprivileged user, so the socket no longer grants root on the host.
- **Per-run Kubernetes Jobs**, which start each run's container through the Kubernetes API, so the worker needs no Docker socket at all. `agent/sandbox.py` drives the `docker` CLI, so this needs a second backend.

Until one of them is in place, the reference deployment accepts the socket only on a dedicated VM that runs nothing else ([deployment.md](deployment.md) §6.5).

### Host-side git

Once the tests have run, the orchestrator runs git in the same workspace, on the host: `_capture_diff()` stages the changes for the Reviewer, `_restore_tree()` undoes an unfinished re-run, and `submit_changes()` commits and pushes them. Git executes commands that a repository's configuration names (hooks, `core.fsmonitor`, filter drivers, `diff.external`, an `ext::` remote), so what the tests leave in the workspace must not reach that configuration. The layers:

1. **The mask.** With the sandbox on, the container sees an empty, read-only tmpfs in place of the workspace's `.git` directory (`Sandbox._run_args()`), so test code can neither read nor change the real one. The mask is added only when `.git` at the top of the workspace is a directory, as in every clone the service makes. A CLI workspace gets none if it is a `git worktree` or a submodule checkout, where `.git` is a file pointing outside the workspace, or a subdirectory of a repository, with no `.git` of its own. The CLI runs no git itself, but test code can then point that file at a git directory it writes in the workspace, or create a `.git` directory, and your next `git add` there runs a clean filter set in its config, with your environment.
2. **No `.git` for the model.** The Coder's file tools refuse every path at or under a `.git` directory ([above](#trusted-mode-what-is-still-protected)).
3. **No nested repositories.** Before every host-side `git add -A`, `agent.github.stage_all()` removes each `.git` entry below the workspace's top level, with a warning in the log: inside a nested repository, git would read that repository's own config. The clone is never recursive, so only planted repositories are removed. Where the index records a gitlink (a submodule's path), nothing inside that directory is staged, so changes there never reach the diff or the PR; anywhere else, a planted repository's files are staged as ordinary files.
4. **Hardened git** (`agent/github.py`). Every git command carries `-c core.hooksPath=/dev/null -c core.fsmonitor= -c protocol.ext.allow=never -c core.attributesFile=/dev/null -c core.excludesFile=/dev/null` (`_GIT_HARDENING`) and runs in the scrubbed environment with `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null` and `GIT_NO_REPLACE_OBJECTS=1` (`_GIT_ENV_HARDENING`; `GIT_CONFIG_GLOBAL` needs git 2.32 or newer). `commit` also gets `--no-verify`, and the Reviewer's diff `--no-ext-diff --no-textconv`. As no system or global config is read, any git setting the agent needs (a proxy, a CA bundle) has to come through `GIT_*` or proxy variables in the environment.
5. **The push** reads nothing from the workspace's config ([above](#trusted-mode-what-is-still-protected); [github.md](github.md) has the mechanics).

The overrides cannot unset a filter driver or `diff.external` that the workspace's own `.git/config` defines; what protects that file is that nothing untrusted can write it. With the sandbox on, nothing can. With it off, test code runs as the worker's user and can write it: it can make host-side git run its commands (as `appuser`, with git's scrubbed environment, so nothing it could not do itself), commit to the agent's branch, move it, or add replace refs. The Reviewer's diff, the comparison before the commit and the undo of an unfinished re-run read git objects with replace refs ignored, and the PR names any file that changed after the review or in commits the agent did not make, but with the sandbox off the reviewed diff is not guaranteed to be what is pushed.

### Running code you don't trust

In the service:

1. Turn the sandbox on with `USE_SANDBOX=true` (or `"use_sandbox": true` on a single `POST /runs`). Build its image with the repository's test dependencies first; the container cannot download them ([The image](#the-image-dockersandboxdockerfile)). Every test run, the baseline included, then happens in the container, and `VERIFY_TESTS` can stay on.
2. Give the worker the Docker socket with `DOCKER_GID` ([deployment.md](deployment.md) §6.4), and leave `ALLOW_UNSANDBOXED_RUNS` off, so that no run can leave the sandbox.
3. If untrusted code has ever run without the sandbox in that worker container, recreate it first: `docker compose up -d --force-recreate worker`.

With the CLI, `--sandbox` is enough, in a workspace with its own `.git` directory, such as a clone; any other workspace gets no mask ([Host-side git](#host-side-git)). What the sandbox still leaves open is listed under [Sandbox mode](#sandbox-mode).

---

## Public API reference

Everything exported by `agent/sandbox.py`.

### `class Sandbox`

```python
Sandbox(
    workspace: str | Path,
    *,
    image:      str  | None = None,   # default SANDBOX_IMAGE
    cpus:       str  | None = None,   # default SANDBOX_CPUS
    memory:     str  | None = None,   # default SANDBOX_MEMORY
    pids_limit: int  | None = None,   # default SANDBOX_PIDS_LIMIT
    timeout_s:  int  | None = None,   # default SANDBOX_TIMEOUT_S (per-command)
    user:       str  | None = None,   # default SANDBOX_USER, else host uid:gid / 65534:65534
    tmpfs_size: str  | None = None,   # default SANDBOX_TMPFS_SIZE
    docker_bin: str          = DOCKER_BIN,
    runner:     Callable[..., subprocess.CompletedProcess] | None = None,   # default subprocess.run
)
```

The constructor validates that `workspace` is a directory (raises `SandboxError` otherwise) and generates a unique container name `aswe-sbx-<hex>`. It does **not** touch Docker yet — no container exists until `start()`. `runner` replaces `subprocess.run` for every docker (and `chmod`) command, which is always handed `env=_docker_env()`; it lets tests drive the whole lifecycle without a daemon (`tests/test_exec_boundary.py`).

**Attributes:** `workspace`, `image`, `cpus`, `memory`, `pids_limit`, `timeout_s`, `user`, `tmpfs_size`, `docker_bin`, `name` (container name), `container_id` (`None` until started).

**Methods:**

| Method | Returns | Description |
|---|---|---|
| `start()` | `Sandbox` (self) | If the container user differs from the host uid, first makes the workspace world-writable (`_ensure_workspace_writable`). Then `docker run -d --rm` the hardened container running `sleep infinity`; records `container_id`; probes once whether the image has coreutils `timeout`. Leaves the container running, not paused. Idempotent (a second call is a no-op). Raises `SandboxError` if the daemon is unreachable, the CLI is missing, the image can't start, or startup exceeds the pull budget. |
| `exec(shell_cmd, *, timeout_s=None)` | `ExecResult` | Run an arbitrary `/bin/sh` command line inside the container: unpause it if paused, `docker exec`, and pause it again, whatever happened. `timeout_s` defaults to the instance's `timeout_s`. If an earlier outer-timeout kill removed the container, or it could not be paused or unpaused, a fresh one is started first. Raises `SandboxError` if Docker can neither freeze nor stop the container. |
| `run_tests(target=None, *, timeout_s=None)` | `str` | Run `python -m pytest -q [target]` in the container and return the loop-shaped string `"exit code: N\n<output>"`. `target` is a workspace-relative path, confined to the workspace. |
| `ensure_frozen()` | `None` | Make sure nothing in the container can run: ask Docker to pause it (already paused is fine), and kill it if that fails. Raises `SandboxError` if it may still be running. The orchestrator calls it before host-side git stages the workspace. |
| `close()` | `None` | `docker rm -f` the container, paused or not (nothing is unpaused first); logs a warning if that fails. Safe to call repeatedly and when never started. |
| `is_running()` | `bool` | Whether the sandbox holds a container (started, paused or not, and not yet removed). |
| `__enter__` / `__exit__` | — | Context-manager sugar: `__enter__` calls `start()`, `__exit__` calls `close()`. |

Private helpers: `_run_args()` (builds the hardening flags), `_run()` (runs every docker and `chmod` command through the runner, with `env=_docker_env()`), `_ensure_workspace_writable()` (`chmod -R a+rwX` on the workspace when the container uid differs from the host's), `_exec_raw()` (the exec + two-layer timeout engine), `_freeze()` / `_thaw()` (pause / unpause), `_discard()` and `_kill_container()` (`docker kill`, then `docker rm -f`), `_docker()`, `_container_path()` (workspace confinement + `/work/...` translation). Module level: `_docker_env()` (the docker CLI's scrubbed environment).

### `class ExecResult` (dataclass)

The outcome of one command. **Fields:** `exit_code: int`, `stdout: str`, `stderr: str`, `timed_out: bool = False`.

| Member | Description |
|---|---|
| `.combined` (property) | `stdout + stderr` concatenated. |
| `.format(limit=MAX_OUTPUT_CHARS)` | Renders `"exit code: N\n<output>"`, output clipped to the last `limit` chars; prepends `TIMED OUT — ` when `timed_out`. This is the exact shape the loop's `run_tests` tool returns. |

A command that merely exits non-zero (e.g. failing tests) is a normal `ExecResult` with a non-zero `exit_code` — **not** an exception.

### `docker_available(docker_bin=DOCKER_BIN) -> bool`

Cheap probe: true only if the `docker` CLI exists **and** a daemon answers (`docker version --format {{.Server.Version}}`, run in `_docker_env()`). Used by the CLI/orchestrator to decide whether a live run is possible, and by the self-test to skip gracefully.

### `class SandboxError(Exception)`

Raised for failures operating the sandbox *itself* — daemon down, CLI missing, image won't start, a container that could be neither frozen nor stopped, or a target path escaping the workspace. Distinct from a non-zero command exit (that's a normal `ExecResult`). When wired into the loop, a `SandboxError` from `run_tests` is caught and re-raised as a recoverable `ToolError` so the model can adapt; `run_test_suite` turns it into `-1`, and from `ensure_frozen()` it ends the run as `sandbox_error`.

### Module constants (env-backed defaults)

`DEFAULT_IMAGE`, `DEFAULT_CPUS`, `DEFAULT_MEMORY`, `DEFAULT_PIDS_LIMIT`, `DEFAULT_TIMEOUT_S`, `DEFAULT_TMPFS_SIZE`, `DOCKER_BIN` (see the Configuration table). Plus tuning constants: `MAX_OUTPUT_CHARS` (16 000 — output is tail-clipped to this before reaching the model), `_OUTER_BUFFER_S` (15 — outer timeout = command timeout + this), `_STARTUP_TIMEOUT_S` (120 — the `docker run` / image-pull budget).

---

## What the self-test checks

`python -m agent.sandbox` (the `_selftest()` entry point). If `docker_available()` is false it prints how to start Docker and exits 0 — importing the module and running the self-test never require a daemon. With a daemon up, it spins a throwaway workspace containing a trivial `test_smoke.py` and checks, in order:

1. **Basic exec** — `echo` + `id` run and return output.
2. **Network is dead** — a socket connect to `1.1.1.1:53` fails (isolation intact).
3. **Root FS is read-only** — `touch /nope` fails.
4. **Workspace is writable** — `touch /work/...` succeeds.
5. **Non-root** — `id -u` is not `0`.
6. **pytest** — if present in the image, `run_tests()` is exercised end-to-end; otherwise it prints a note to bake pytest in.
7. **Wall-clock timeout** — `sleep 30` with `timeout_s=2` comes back `timed_out`.
8. **Frozen between commands** — a loop that one command leaves running in the background, appending to a file in the workspace, must not make the file grow while no command runs.

The isolation checks (2–5, 7 and 8) print ✓ or ✗. A ✗ does not change the exit code (only a `SandboxError` makes it non-zero), so read the output rather than relying on the exit status.

It cleans up the container and temp workspace on exit (including on failure). Inside the compose worker, put that workspace under the same-path mount. From the default `/tmp`, the daemon mounts an empty host directory in its place ([Under docker-compose](#under-docker-compose-the-workspace-mount)), so the workspace check fails and the freeze check proves nothing:

```bash
docker compose exec -e TMPDIR=/var/agent/workspaces worker python -m agent.sandbox
docker ps -a --filter name=aswe-sbx      # on the host, afterwards: nothing left
```

---

## The image (`docker/sandbox.Dockerfile`)

Because the container has **no network**, nothing can be `pip install`-ed at run time. Test dependencies must be **baked into the image ahead of time**. The provided Dockerfile starts from `python:3.12-slim-bookworm` and adds `pytest`:

```bash
docker build -f docker/sandbox.Dockerfile -t auto-swe-sandbox:latest .
SANDBOX_IMAGE=auto-swe-sandbox:latest python -m agent.sandbox
```

`bash docker/build-sandbox.sh` runs the same build.

For a specific target repo, extend this image (or build a per-repo variant) with that repo's requirements. **In production**, pin the base image by digest for a reproducible supply chain.

A locally built image such as `auto-swe-sandbox:latest` must be on the host before a run starts it. A missing one is pulled by `docker run`, within the 120 s startup budget, but the worker's docker CLI holds no registry credentials (its configuration is the empty `/etc/docker-cli`), and its scrubbed environment carries no credential variables, so a credential helper that reads them (the AWS keys an ECR helper uses, say) cannot authenticate the pull either: pull a private `SANDBOX_IMAGE` on the host first. The same goes for `python -m agent.loop --sandbox` with such a helper.

## Configuration (env)

| Variable | Default | Meaning |
|---|---|---|
| `SANDBOX_IMAGE` | `python:3.12-slim-bookworm` | Image to run (bake in test deps). `.env.example` and `docker-compose.yml` set `auto-swe-sandbox:latest`. |
| `SANDBOX_CPUS` | `1` | CPU limit. |
| `SANDBOX_MEMORY` | `2g` | Memory limit. |
| `SANDBOX_PIDS_LIMIT` | `256` | Max processes (fork-bomb guard). |
| `SANDBOX_TIMEOUT_S` | `300` | Per-command wall-clock limit, which the Coder's `run_tests` gets. The orchestrator's baseline and verification runs pass their own, `RUN_TESTS_TIMEOUT` (300 s, a constant in `agent/loop.py`). |
| `SANDBOX_TMPFS_SIZE` | `64m` | Size of the writable `/tmp`. |
| `SANDBOX_USER` | host `uid:gid` where `os.getuid` exists, i.e. Linux and macOS (`65534:65534` if the host process is root); `65534:65534` on Windows | Non-root user in the container; `1001:1001`, the worker's own, under docker-compose. |
| `DOCKER_BIN` | `docker` | Docker CLI to shell out to (under docker-compose, the one in the worker image). |

Settings outside this module decide whether and where the sandbox runs:

| Variable | Default | Meaning |
|---|---|---|
| `USE_SANDBOX` | `false` | Turns the sandbox on for the service (read by `app/main.py` at start). |
| `ALLOW_UNSANDBOXED_RUNS` | `false` | Lets a run go without the sandbox where it is otherwise refused ([The Docker socket](#the-docker-socket)); read by the api and the worker at start. |
| `DOCKER_GID` | unset (compose adds 1001) | `docker-compose.yml` only: the host group that owns the Docker socket, added to the worker ([The Docker socket](#the-docker-socket)). |
| `WORKSPACES_HOST_DIR` | `/var/agent/workspaces` | `docker-compose.yml` only: the host side of the workspace mount ([above](#under-docker-compose-the-workspace-mount)). |
| `DOCKER_HOST` | unset | The docker CLI's own; when set, `run_issue` counts a Docker daemon as reachable. `docker-compose.yml` never passes it. |

Under docker-compose every one of these reaches the worker through the `x-agent-env` block of `docker-compose.yml`, except `DOCKER_GID` and `WORKSPACES_HOST_DIR`, which configure the worker service itself, and `DOCKER_HOST`. Recreate the api and the worker after changing one (`docker compose up -d --force-recreate api worker`, [deployment.md](deployment.md) §4.1).

## Design notes & upgrade path

- **No new dependency.** Like `github.py` shelling out to `git`, the sandbox shells out to the `docker` CLI rather than pulling in the Docker SDK. Fewer moving parts, easy to reason about.
- **The non-root/bind-mount gotcha.** On native Linux, a bind-mounted host directory is owned by the host uid; a generic `nobody` (65534) then can't write to it. So on POSIX the default user is the host's own `uid:gid` (still non-root), which keeps `/work` writable. If the host process is itself root (common in WSL), mapping root into the container would defeat the non-root guarantee, so `65534` is used instead, and `start()` makes the per-run workspace world-writable whenever the container uid differs from the host's. On Windows, which has no `os.getuid`, `65534` is used; Docker Desktop's VM handles mount permissions there. Override with `SANDBOX_USER`.
- **Freeze rather than kill.** Between commands the container is paused, not emptied: killing its processes from inside (`kill -KILL -1`) would leave PID 1, which a same-user process can take over with ptrace where the host's Yama setting allows it. `docker pause` freezes PID 1 too.
- **Runtime hardening.** The first release uses plain Docker with the hardening above. For truly hostile repos the upgrade path is a stronger runtime — gVisor or Kata.
- **Getting a daemon to the worker.** `docker-compose.yml` mounts the host's Docker socket into the worker, and access to that socket amounts to root on the host. The reference deployment accepts this only on a dedicated VM that runs nothing else ([deployment.md](deployment.md) §6.5). The alternatives — a socket proxy, a rootless daemon, per-run Kubernetes Jobs — are still an open question; see [The Docker socket](#the-docker-socket).
