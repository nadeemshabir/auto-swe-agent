# Deployment — Azure VM

How this system is deployed, why it ended up this shape, what went wrong getting
there, and how to change it afterwards.

Written 2026-08-03, from the actual deployment rather than from a plan.
Updated 2026-12 for the compose, image and sandbox changes made since
(§2, §4, §6.4–6.5, §7, §8).

---

## 1. What is running

| | |
|---|---|
| **URL** | `https://auto-swe-nadeem.centralindia.cloudapp.azure.com` |
| **Host** | Azure VM `auto-swe-vm`, Standard **B2pls_v2** — 2 vCPU, 4 GB, **arm64** |
| **Region** | Central India |
| **OS** | Ubuntu Server 24.04 LTS (arm64), Docker 29.7.1 |
| **Cost** | ~$16/mo VM + ~$5/mo disk, less whatever auto-shutdown saves |
| **Auto-shutdown** | 11:59 PM IST daily |

Five containers, from `docker-compose.yml` plus a VM-only
`docker-compose.override.yml`:

```
caddy      TLS termination, Let's Encrypt, :80 + :443 -> api:8000
api        FastAPI gateway — webhooks, read API, manual trigger
worker     Celery — the orchestrator (Planner -> Coder -> Reviewer)
postgres   system of record (runs, run_steps, webhook_events)
redis      Celery broker
```

Azure resources — everything else was deleted:

```
auto-swe-vm              the VM
auto-swe-vm-ip           public IP (the DNS label points here)
auto-swe-vm-nsg          firewall: 22, 80, 443 ONLY
auto-swe-vm-vnet         network
auto-swe-vm361           NIC
auto-swe-vm_key          SSH public key
auto-swe-vm_OsDisk_...   64 GB disk — holds the database
```

> **Do not delete the NSG or the disk.** The NSG is the only network protection
> on a host whose worker mounts the Docker socket. The disk holds Postgres.

---

## 2. Why a VM and not a container platform

The original plan targeted Azure Container Apps. It was abandoned partway, and
the reasoning is worth keeping because it is the sort of thing that looks like a
mistake later if undocumented.

**The sandbox needs a Docker daemon.** `agent/sandbox.py` doesn't just *run in* a
container — it *creates* them (`docker run`, `docker exec`) to give each run a
network-isolated box with a read-only root filesystem and `.git` masked.
Container Apps, ACI and App Service give you no daemon. On those platforms the sandbox has to be
abandoned, and untrusted repository code then executes right next to your GitHub
token and API keys.

**A multi-service stack with state is cheaper on one box.** Container Apps pushed
toward *managed* Postgres and *managed* Redis, since container platforms are
built for stateless workloads. Those two together cost more than the entire VM.
The "modern" path was the expensive one here.

**The count of moving parts.** The VM runs the same `docker-compose.yml` already
tested locally. One resource, one bill, no ingress configuration, no cascade
deletes.

The trade accepted: **you own the machine** — patching, firewall, TLS, backups.
`unattended-upgrades` handles security patches; Caddy handles TLS; backups are
still open (§6.1).

### Where the sandbox stands

`USE_SANDBOX=false` today, so the VM runs in trusted mode: repo tests execute
**inside the worker container**, as its user, next to `GITHUB_TOKEN` and the
LLM keys. They get a scrubbed environment, the worker's own processes are
non-dumpable, and each test run's processes are killed when it ends, so the
credentials are out of their direct reach. But the tests share the worker's
network (the internet; Redis, which has no password; Postgres, whose password
is fixed in `docker-compose.yml`) and files, a process they start in a
session of its own outlives the run and can read the GitHub token header of a
later push, and whatever they change in the container stays until it is
recreated. [sandbox.md](sandbox.md#security-model) has the full list. Fine for
first-party repos behind `AGENT_REPO_ALLOWLIST`; **not fine** for code you did
not write. After any run that executed code you do not trust without the
sandbox, recreate the worker before trusting it again:

```bash
docker compose up -d --force-recreate worker
```

With the sandbox off, the worker must not be able to use the Docker socket:
if it can, every run ends as `sandbox_required`, unless
`ALLOW_UNSANDBOXED_RUNS=true`, which has no place on this VM (§6.4, §6.5).

Turning the sandbox on needs no change to the agent's code, but on this VM it
is more than a config flip — see §6.4: the sandbox image must carry the target
repo's test dependencies, and the worker must be able to drive the host's
Docker daemon. Every test run, the baseline included, then happens in the
sandbox.

---

## 3. Problems hit, and what they actually were

Every one of these cost real time. None would have shown up in local testing.

### 3.1 Azure Cache for Redis was retired mid-setup

```
Azure Cache for Redis is retiring, create Azure Managed Redis instead.
```

The replacement quoted **$25/month** — for what is, in this design, a pure
broker with no correctness responsibility. Postgres is the system of record;
losing Redis loses in-flight queue state and nothing else.

**Resolution:** deleted it. On the VM, Redis is a container costing nothing extra.
*Lesson: check what a component actually guarantees before paying for guarantees.*

### 3.2 Container Apps: the wizard silently reused the wrong image

A Container App named `redis` was created running `auto-swe-api:v1`. The form had
retained "Azure Container Registry" from the previous app, and **Deployment
source** had defaulted to *Source code or artifact* rather than *Container image*.

It reported **Running**, because the api image starts uvicorn happily without a
database — it only fails when a request arrives. So "Running" proved nothing.

**Resolution:** read the app's JSON (`image`, `targetPort`, `transport`,
`external`, `minReplicas`) instead of trusting the status column.
*Lesson: a green status is not evidence the right thing is running.*

### 3.3 Deleting a Container Apps Environment deleted every app in it

```
ManagedEnvironmentNotReadyForAppCreation ... state 'ScheduledForDelete'
```

Removing the misconfigured app took the environment, and the environment took the
working api app with it.
*Lesson: delete the app, never the environment.*

### 3.4 VM creation looked blocked — it was an unregistered provider

The quota page was empty with a small banner: *"The selected provider is not
registered."* **`Microsoft.Compute` had never been registered** on the
subscription. Not a student-tier restriction, not a quota — a switch that had
never been flipped.

Registering it took two minutes and revealed **6 vCPUs available, 0 used**.
*Lesson: read the banner before believing the empty table.*

### 3.5 Every cheap VM size appeared unavailable

The size picker grouped them: *Unsupported availability zone*, *Incompatible with
Trusted launch virtual machines*. Two defaults were filtering everything cheap:

- **Security type: Trusted launch** — B-series is older hardware and doesn't
  support it → set to **Standard**
- **A pinned availability zone** → set **No infrastructure redundancy required**

Only `D2s_v3` at **$76.65/month** remained selectable. After both changes,
`B2pls_v2` at **~$16/month** appeared — a quarter of the price.

### 3.6 The 9.7 GB worker image — twice

**First time (x86):** the image carried **2.7 GB of NVIDIA CUDA packages**.
`requirements.txt` pins `sentence-transformers`, which pulls the default GPU
build of torch. Nothing here uses a GPU: the only local model is the MiniLM
embedder, on CPU, and every LLM call is a remote API request.

Fixed by installing torch from PyTorch's CPU index first: **9.74 GB → 3.19 GB**.

**Second time (arm64) — a wrong assumption in the fix itself.** The fix was
guarded to x86 only, on the reasoning that ARM Linux torch is CPU-only anyway.
That is outdated: PyPI publishes CUDA builds for aarch64 too (Grace/GH200-class
servers). The ARM build produced `torch 2.13.0+cu130`, 2.9 GB of nvidia, 652 MB
of triton — **9.75 GB**.

Verified empirically instead of reasoning again: `pip download` against the CPU
index on the ARM host returned a **148 MB aarch64 wheel**. Guard removed.
**9.75 GB → 3.03 GB.**

*Lesson: when a platform assumption is cheap to test, test it.*

### 3.7 A credential nearly reached GitHub

Push protection rejected a push: a timestamped `.env.bak` — created before
editing `.env` — had been swept in by `git add -A`. `.gitignore` covered `.env`
but not `.env.bak.*`.

Nothing leaked. `.gitignore` now covers `.env`, `.env.*` and `*.env`, verified
against `.env.bak.123`, `.env.local` and `prod.env`.

### 3.8 A healthcheck that could never pass

The worker sat "unhealthy" while working perfectly. The check pinged
`celery@$$HOSTNAME` — and in `sh`, `$$` is the **shell's PID**, so it resolved to
`celery@131HOSTNAME`, a node that has never existed.

It had been failing since it was written. Fixed by dropping `--destination`.

*Lesson: a healthcheck that can only fail is worse than none — it teaches you to
ignore container status, so the day the worker really dies you won't notice.*

### 3.9 WSL could not use the downloaded SSH key

The `.pem` landed in `/mnt/c/Users/.../Downloads`. Windows filesystems in WSL
can't hold Unix permissions, so `chmod 600` silently does nothing and SSH refuses
the key as "too open." Copy it into the WSL filesystem first:

```bash
cp "/mnt/c/Users/<you>/Downloads/auto-swe-vm_key.pem" ~/.ssh/
chmod 600 ~/.ssh/auto-swe-vm_key.pem
```

### 3.10 The VM built stale code

The VM clones from GitHub — which was two commits behind everything built that
day. It would have deployed code without the sandbox flag, the provider config,
or the image fix.

*Lesson: on a git-based deploy, "it works locally" is irrelevant. Push first.*

---

## 4. Making changes

### 4.1 Config only — `.env`

Models, budgets, allowlist, sandbox flag.

```bash
ssh -i ~/.ssh/auto-swe-vm_key.pem azureuser@auto-swe-nadeem.centralindia.cloudapp.azure.com
cd ~/auto-swe-agent
nano .env
docker compose up -d --force-recreate api worker
```

⚠️ **The restart is mandatory.** Settings are read **once at process start**,
by the api and the worker alike: both check `AGENT_REPO_ALLOWLIST` and
`ALLOW_UNSANDBOXED_RUNS`, the api reads `USE_SANDBOX`, and the worker the
model settings. Editing `.env` alone changes nothing, and the symptom is
silent: webhooks return 204 and are ignored, looking exactly like a broken
webhook (or, with only the api recreated, runs end as `repo_not_allowed`).

⚠️ **A setting reaches the containers only if Compose passes it through.** The
images do not contain `.env`; Compose reads it only to fill in the `${...}`
references in `docker-compose.yml`. Its `x-agent-env` block lists every
variable the code reads, each written so that a value `.env` leaves blank
means its default, and `tests/test_compose_env.py` fails when a new one is
missing. Three are left out on purpose: `GIT_AUTHOR_NAME` and
`GIT_AUTHOR_EMAIL` (git reads them in
every process, a target repo's own tests included; the agent commits as
`auto-swe-agent`) and `DOCKER_HOST` (it would hand the worker the host shell's
daemon address). `REDIS_URL`, `DATABASE_URL` and `WORKSPACE_ROOT` are fixed in
the file, and `WORKSPACES_HOST_DIR` and `DOCKER_GID` configure the worker
service itself (§6.4). Anything else goes in `docker-compose.override.yml`,
such as a proxy or CA bundle for git: host-side git reads no system or global
git config, only `GIT_*` and proxy variables from its environment. Do not set
`GIT_NO_LAZY_FETCH=0` there; it turns back on the lazy fetch that git's May
2024 security fix keeps out of the push ([github.md](github.md)).
`docker exec auto-swe-worker printenv <NAME>` prints nothing for a variable
that did not arrive.

Confirm it took effect:

```bash
curl -s https://auto-swe-nadeem.centralindia.cloudapp.azure.com/readyz
# {"status":"ready","redis":"ok","db":"ok","sandbox":"off"}
docker exec auto-swe-api printenv AGENT_REPO_ALLOWLIST
```

### 4.2 Code changes

```bash
# laptop
python -m pytest tests/ -q          # the full suite; runs offline, no API key or Docker
git push origin master

# VM
cd ~/auto-swe-agent
git pull origin master
docker compose build
docker compose up -d
```

Python source is copied into the images, so every change, not only one to
`requirements.txt` or a Dockerfile, needs the rebuild before `up -d` recreates
the containers — it's fast because the dependency layer is cached. Now and
then rebuild the worker without the cache, `docker compose build --pull
--no-cache worker`, to pick up Debian's security updates for the image's
packages, git among them.

⚠️ **The first pull that includes the December 2026 compose change needs one
manual step.** The worker's workspaces moved from a named volume to a host bind
mount at `/var/agent/workspaces` (the sandbox needs the files at the same path
on the host; see [sandbox.md](sandbox.md)). Create that directory for the
worker's user before `docker compose up -d` — §7, step 6.

### 4.3 Database schema changes

```bash
# laptop — create the migration
alembic revision -m "description"
# edit it, then test against SQLite
DATABASE_URL="sqlite:///$(pwd)/scratch.db" alembic upgrade head
git push origin master

# VM — the migrate container applies it on next start
git pull origin master && docker compose up -d
docker logs auto-swe-migrate
```

⚠️ **SQLite and PostgreSQL take different code paths.** Migration
`c4d1e88a5f27` uses `op.drop_constraint` on Postgres and `batch_alter_table`
elsewhere — the Postgres branch was untested until the first real deploy. Read
the `auto-swe-migrate` logs on the first run after any migration.

### 4.4 Adding a repository — three steps, in this order

```bash
# 1. allowlist, on the VM
nano ~/auto-swe-agent/.env      # append to AGENT_REPO_ALLOWLIST, comma-separated

# 2. restart both — the step people miss; the api and the worker each check it
docker compose up -d --force-recreate api worker

# 3. webhook (laptop or VM)
bash scripts/setup_webhook.sh --repo owner/name \
  --url https://auto-swe-nadeem.centralindia.cloudapp.azure.com
bash scripts/setup_webhook.sh --repo owner/name --ping     # expect 204
```

The allowlist and the webhook do different jobs. The webhook is how GitHub
*tells* the server; the allowlist is the server deciding whether to *accept*.
Both are required — the allowlist alone does nothing.

`setup_webhook.sh` reads `GITHUB_TOKEN`, `GITHUB_WEBHOOK_SECRET` and, for
GitHub Enterprise, `GITHUB_API_URL` (trailing slashes dropped) from the
environment or `.env`; an exported value wins. The token needs the
`admin:repo_hook` (or classic `repo`) scope for this. The script needs curl
7.55 or newer and keeps both secrets off every command line: curl reads the
token from a header file only you can read (mode 0600, in `$TMPDIR`, removed on
exit, on error and on Ctrl-C), and the request bodies, which carry the webhook
secret, from stdin.

Your `GITHUB_TOKEN` also needs **write** access, since the agent pushes a branch
and opens a PR. It reaches git only as an `Authorization` header in the
environment of `clone`, `ls-remote` and `push`, never in a URL or
`.git/config`, which needs git 2.31 or newer in the worker (the image ships
Debian bookworm's 2.39). An invalid or expired token ends the run before any
model call.

### 4.5 Rotating secrets

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # AGENT_API_TOKEN
python3 -c "import secrets; print(secrets.token_hex(32))"       # GITHUB_WEBHOOK_SECRET
```

`GITHUB_WEBHOOK_SECRET` must match **wherever `setup_webhook.sh` runs from**, or
every delivery 403s. Simplest: change it on the VM and run the script there.

### 4.6 The worker image

`docker/worker.Dockerfile` limits what code running in the worker, without the
sandbox, can change for later runs or read
([sandbox.md](sandbox.md#security-model)):

- `/app`, the agent's code, is root-owned and read-only for `appuser` (uid
  1001), the user the worker runs as. Python writes no `.pyc` there.
- The embedding cache is `EMBEDDING_CACHE_DIR=/var/agent/embedding-cache`
  (compose passes the same path as its default) and the Hugging Face cache
  `HF_HOME=/opt/hf-cache`, with the default embedding model downloaded at
  build time. `appuser` owns both. They live in the container: recreating it
  empties the embedding cache and resets the Hugging Face one to the image's.
  Mount a volume at `/var/agent/embedding-cache` to keep the vectors.
- `PYTHONNOUSERSITE=1` turns off Python's user site-packages, and
  `DOCKER_CONFIG=/etc/docker-cli` gives the docker CLI an empty, root-owned
  configuration instead of `~/.docker`: no contexts, plugins or stored
  registry credentials, so a private `SANDBOX_IMAGE` must be pulled on the
  host.
- The healthcheck (`celery inspect ping`) starts from execute-only copies of
  `dash` and `env` (`/usr/local/bin/healthcheck-sh` and `healthcheck-env`,
  mode 0711, owned by root), so no `appuser` process can read the full
  environment Docker starts it with, and the probe gets a minimal one. That
  relies on the host's `fs.suid_dumpable` being 0 (the default) or 2.
- The worker's processes are non-dumpable (`workers/__init__.py`), so
  attaching a debugger or profiler to them needs `CAP_SYS_PTRACE`, which the
  compose worker does not have.
- git is Debian bookworm's (2.39). The identity in `/etc/gitconfig` serves
  other git processes in the container (a repo's own tests, an operator's
  shell); the agent's git reads no system or global config and commits with
  the identity it writes into each clone.
- The Docker CLI is the static 27.3.1 build for the image's architecture
  (amd64 or arm64; any other fails the build).

None of this makes a worker trustworthy again once untrusted code has run in
it without the sandbox: recreate it (§2).

---

## 5. Daily operation

```bash
# start / stop (portal, or az CLI)
# stopping DEALLOCATES — compute billing stops, disk persists

# containers auto-start on boot (restart: unless-stopped), so
# starting the VM is the only step. ~2 minutes to healthy.

docker compose ps                       # status
docker compose logs -f worker           # watch a run
curl https://.../readyz                 # from anywhere
curl https://.../runs                   # run history
curl https://.../runs/<id>/steps        # full trace incl. tool calls
```

**Auto-shutdown at 11:59 PM IST** stops the VM. The webhook is dead until you
start it again. If a run is in flight it dies — `_reap_stale_runs()` marks the
row `stale` on the next run for that issue, once the row is older than
`MAX_WALLCLOCK_S` plus five minutes, so the issue isn't blocked forever.

---

## 6. Known gaps

### 6.1 No database backups
Postgres lives in a Docker volume on one disk. Losing the VM loses all run
history. Fix: `pg_dump` on a cron to Azure Blob Storage, or managed Postgres.

### 6.2 Webhook runs are not rate limited
`RUNS_RATE_LIMIT` guards `POST /runs` only. **Anyone who can open an issue on an
allowlisted repo can start a run costing up to roughly `MAX_USD`.** On a public
repo that is a real spending risk. Options: lower `MAX_USD`, or gate on a label
by restricting `_ACTIONABLE_ISSUE_ACTIONS` in `agent/github.py`.

### 6.3 Rate limiting is per-process
In-memory, so it does not survive a restart and would not be shared across
replicas. Fine for one API container.

### 6.4 Enabling the sandbox needs more than the flag
- **Dependencies.** The sandbox has **no network** and runs a bare
  `python -m pytest` against the *image's* site-packages.
  `docker/sandbox.Dockerfile` contains only pytest, so any repo whose tests
  import a third-party package will fail inside it. The image must carry the
  target repo's dependencies, and how to supply them is still undecided: a
  pre-baked per-repo image, a vetted offline package mirror, or a short audited
  install step with network.
- **The image, on the host.** Build it on the VM with
  `bash docker/build-sandbox.sh`, which tags `auto-swe-sandbox:latest`,
  compose's default `SANDBOX_IMAGE`. The worker's docker CLI has no registry
  credentials, so pull a private image on the host first.
- **Socket access.** The worker runs as the non-root `appuser`, which can use
  the mounted socket only once compose adds the group that owns it. On the
  host, `stat -c %g /var/run/docker.sock` prints that GID: put it in `.env` as
  `DOCKER_GID`, together with `USE_SANDBOX=true`, and recreate the worker.
  `docker exec auto-swe-worker docker version` must then print a `Server`
  section. With `DOCKER_GID` unset, compose adds GID 1001, `appuser`'s own
  group, which grants nothing — unless the socket itself is owned by GID 1001
  (a docker group made with a plain `groupadd docker` on a host whose first
  user has 1000 can get it). The worker then reaches the socket anyway, and
  with the sandbox off every run ends as `sandbox_required`. On such a host,
  turn the sandbox on, remove the socket mount from the worker, or knowingly
  set `ALLOW_UNSANDBOXED_RUNS=true` (§6.5).
- **Pausing.** The sandbox pauses its container between commands, which needs
  a daemon that can freeze containers: rootful Docker, as here, or any daemon
  on cgroup v2. Where it cannot, the worker logs `could not pause it`, kills
  the container after every command, and starts a fresh one for the next.
- **The workspace mount.** Sandbox containers are siblings started through the
  host daemon, which resolves the workspace path on the host. Keep the
  same-path bind mount from `docker-compose.yml`, with `WORKSPACES_HOST_DIR`
  left at its default ([sandbox.md](sandbox.md#under-docker-compose-the-workspace-mount)).
- **The baseline runs in the sandbox too.** The sandbox starts right after the
  clone, before any test run, so `VERIFY_TESTS` can stay on. A test dependency
  the image lacks fails the baseline as well, so PRs report
  `failed_preexisting` rather than a regression: check the worker log's
  `baseline suite exit code` after the first sandboxed run (2 is a collection
  error).
- **The Docker CLI** in the worker image is downloaded for the image's
  architecture, so the arm64 VM needs no change there.

### 6.5 Docker socket = root on the host
`agent/sandbox.py` needs it, so the worker mounts it. Anything that runs code
in the worker while the worker can use the socket is root on this VM. So no
repository code runs there next to it: with the sandbox on, every test run
happens in the sandbox; with it off, the worker refuses runs while it can
reach the socket (`sandbox_required`), and the api refuses `POST /runs` with
`"use_sandbox": false` while `USE_SANDBOX` is on. `ALLOW_UNSANDBOXED_RUNS=true`
lifts both refusals; leave it off here. Acceptable **only** because: the VM
runs nothing else, the token is scoped to the allowlist, and the NSG allows
22/80/443. If any stops being true, revisit. The alternatives (a socket proxy
that passes only the Docker commands `agent/sandbox.py` issues and holds `run`
to the sandbox's own options, a rootless daemon, per-run Kubernetes Jobs) are
still an open question; [sandbox.md](sandbox.md#the-docker-socket) has what
each option involves.

---

## 7. Rebuilding from scratch

1. VM: Ubuntu 24.04 **arm64**, B2pls_v2, Security type **Standard**, **no zone**,
   ports 22/80/443, 64 GB disk. Set a **DNS label** — free, survives IP changes,
   and Let's Encrypt will issue against it.
2. `curl -fsSL https://get.docker.com | sudo sh && sudo usermod -aG docker $USER`
3. 2 GB swap, `unattended-upgrades`
4. `git clone`, create `.env` from `.env.example` with **fresh** secrets
5. `Caddyfile` with the DNS name, and `docker-compose.override.yml` adding caddy
   and `--concurrency=1`
6. `sudo mkdir -p /var/agent/workspaces && sudo chown 1001:1001 /var/agent/workspaces`
   (or the directory `WORKSPACES_HOST_DIR` names, if you set it).
   The worker keeps its workspaces in this host directory (a same-path bind
   mount in `docker-compose.yml`) and runs as uid 1001 (`appuser` in
   `docker/worker.Dockerfile`). A directory Docker creates on its own belongs
   to root, and every run then fails at the clone with a permission error.
7. With the sandbox: `bash docker/build-sandbox.sh`, and `USE_SANDBOX=true`
   plus `DOCKER_GID` in `.env` (§6.4). Without it: check that
   `stat -c %g /var/run/docker.sock` does not print 1001.
8. `docker compose up -d`, check `docker logs auto-swe-migrate`
9. `bash scripts/setup_webhook.sh --repo ... --url https://<dns>` then `--ping`
10. The checks in §8

Roughly 30 minutes, most of it the ARM image build.

---

## 8. Verify on the VM

Checks for a fresh VM, and for any deploy that changes the compose file, an
image or a security setting. Run them on the VM in `~/auto-swe-agent`;
`localhost:8000` is the api's loopback port.

**Configuration.** Compose must accept the file, and both containers must hold
what `.env` says, or the defaults:

```bash
docker compose config --quiet && echo valid
docker exec auto-swe-api printenv AGENT_REPO_ALLOWLIST USE_SANDBOX ALLOW_UNSANDBOXED_RUNS
docker exec auto-swe-worker printenv AGENT_REPO_ALLOWLIST ALLOW_UNSANDBOXED_RUNS VERIFY_TESTS EMBED_MODEL
```

**The worker image**, after `docker compose build worker && docker compose up -d`:

```bash
docker compose exec worker sh -c 'id; stat -c "%U:%G %a %n" /app /app/agent /var/agent/embedding-cache /opt/hf-cache /usr/local/bin/healthcheck-sh /usr/local/bin/healthcheck-env; touch /app/x 2>/dev/null || echo "/app is read-only"; echo $EMBEDDING_CACHE_DIR $HF_HOME $PYTHONNOUSERSITE $DOCKER_CONFIG'
docker inspect --format '{{.State.Health.Status}}' auto-swe-worker
docker compose exec worker docker version
docker compose exec worker git --version
docker compose exec worker python -m agent.github
docker compose exec -e HF_HUB_OFFLINE=1 worker python -c "from agent import retrieval; print(retrieval.get_embedder())"
```

Expect `uid=1001(appuser)`, with the `DOCKER_GID` group only if you set it;
`/app` and `/app/agent` owned by root with no group or other write bit; both
caches owned by `appuser`; the healthcheck copies `root:root 711`;
`/app is read-only`; and the four values
`/var/agent/embedding-cache /opt/hf-cache 1 /etc/docker-cli`. The health
status is `starting` until the first check passes, then `healthy`: within
about a minute of the worker starting, as the image checks every 60 s.
`docker version` shows a `linux/arm64` client, and a `Server`
section only once the worker may use the socket. git must be 2.31 or newer for
the token header, and the push relies on git's May 2024 security fixes (in
2.39.4, or backported by Debian), which `build --pull --no-cache` picks up
(§4.2). `python -m agent.github` ends with `self-test OK`, and the embedder
loads without the network.

**The non-dumpable worker:**

```bash
docker compose exec worker sh -c 'cat /proc/1/environ >/dev/null && echo READABLE || echo BLOCKED'
docker compose logs worker | grep 'non-dumpable'
```

The first prints `Permission denied` and `BLOCKED` (PID 1 is the Celery main
process); the second prints nothing.

**The Docker socket.** On the host, `stat -c %g /var/run/docker.sock` must not
print 1001 while the sandbox is off (§6.4). In the worker,

```bash
docker compose exec worker python -c "import os; print(os.access('/var/run/docker.sock', os.R_OK | os.W_OK))"
```

prints `False` with the sandbox off, so runs go ahead, and `True` once
`DOCKER_GID` is set for the sandbox.

**The sandbox**, with `USE_SANDBOX=true` and `DOCKER_GID` set:

```bash
docker compose exec -e TMPDIR=/var/agent/workspaces worker python -m agent.sandbox
docker ps -a --filter name=aswe-sbx
```

The self-test prints ✓ for the network, root FS, workspace, user, timeout and
`frozen` checks and ends with `self-test OK`, and `docker ps` then lists no
container. During a sandboxed run,
`docker events --filter event=pause --filter event=unpause` shows a `pause`
after each test run and an `unpause` before the next; the worker log shows
`starting hardened sandbox` before `indexing codebase` and
`baseline test run`; and no docker CLI process in the worker carries a
secret, so this prints `0`:

```bash
docker compose exec worker sh -c 'for p in /proc/[0-9]*; do [ "$(cat $p/comm 2>/dev/null)" = docker ] && tr "\0" "\n" < $p/environ; done' | grep -cE 'GITHUB_TOKEN|_API_KEY|WEBHOOK_SECRET|AGENT_API_TOKEN|DATABASE_URL'
```

**The opt-out refusal**, with `USE_SANDBOX=true` and `ALLOW_UNSANDBOXED_RUNS`
unset, for an allowlisted repository, answers 400 and starts nothing. Export
`AGENT_API_TOKEN` in your shell first, with the value from `.env`: the token
is checked before the sandbox choice, so without it the answer is 401 (503
if the server has no token set):

```bash
curl -s -w '\n%{http_code}\n' -X POST localhost:8000/runs \
  -H "X-Agent-Token: $AGENT_API_TOKEN" -H 'Content-Type: application/json' \
  -d '{"repo": "owner/name", "issue_number": 1, "use_sandbox": false}'
```

**The worker's allowlist.** With `AGENT_REPO_ALLOWLIST` set (without one, the
worker would really run the task), put a task for a repository outside it
straight on the queue:

```bash
docker exec auto-swe-worker celery -A workers call workers.run_issue --args '["owner/not-allowed", 1]'
curl -s 'localhost:8000/runs?status=repo_not_allowed&limit=1'
```

The run is recorded as `repo_not_allowed`, with nothing cloned, no comment on
any issue, and an ERROR line in the worker log.

**A real re-run.** Re-trigger an issue whose `agent/issue-N` branch and PR
exist (label it again, reopen it, or `POST /runs`). The run ends `completed`;
the worker log says
`refs/heads/agent/issue-N exists on the remote at <sha>; replacing it`; the
PR's title and body describe the new run; and the issue gets
`Pull request updated`. That also shows your kind of token works as an
`Authorization` header for clone and push and may edit pull requests. With
GitHub Enterprise, run `bash scripts/setup_webhook.sh --repo owner/name --list`
once as well.

**Leftovers**, after a few runs:

```bash
docker compose exec worker sh -c 'grep -E "^(Name|State)" /proc/[0-9]*/status; ls -d /tmp/agent-push-* 2>/dev/null; df -h /tmp'
docker compose logs worker | grep -E 'PermissionError|is a model for'
```

Only Celery's processes (and this shell) should be listed, none in state `Z`
(a zombie); no `agent-push-*` directory should remain, and `/tmp` needs room
for a copy of the largest target repository's git objects during a push. The
log grep prints nothing: `PermissionError` points at a cache the worker cannot
write, and `is a model for` at an `LLM_PROVIDER` and `LLM_MODEL` that
disagree. Recreating the worker clears leftovers (§2); do not add
`init: true` to reap zombies ([sandbox.md](sandbox.md#trusted-mode-what-remains)
says why).

**The image's git.** To run the git-dependent tests against the image's own
git (Debian bookworm's), with no network and none of the deployment's
settings:

```bash
docker run --rm --network none -v "$PWD/tests:/app/tests:ro" "$(docker compose images -q worker)" \
  python -m pytest -q -p no:cacheprovider tests/test_exec_boundary.py \
  tests/test_git_token_isolation.py tests/test_github_rerun.py \
  tests/test_orchestrator_hardening.py tests/test_orchestrator_review_order.py
```
