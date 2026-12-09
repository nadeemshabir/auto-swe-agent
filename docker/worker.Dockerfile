# docker/worker.Dockerfile
# Packages the Celery worker — the agent's "body" that does all heavy lifting.
#
# Responsibilities:
#   • Execute run_issue tasks dequeued from Redis
#   • Clone repositories, run the ReAct loop, call the LLM provider
#   • Index codebases with tree-sitter + sentence-transformers + ChromaDB
#   • Manage the ephemeral sandbox containers (through the host's Docker socket,
#     mounted in; not docker-in-docker)
#   • Commit changes, push branches, and open pull requests via GitHub API
#
# This image IS heavy — it includes all ML dependencies. Keep the api image
# lean by never adding these deps there.
#
# Build:
#   docker build -f docker/worker.Dockerfile -t auto-swe-worker:latest .
#
# Run (standalone, for local testing):
#   docker run --env-file .env \
#       -v /var/run/docker.sock:/var/run/docker.sock \
#       -v /var/agent/workspaces:/var/agent/workspaces \
#       auto-swe-worker:latest
#
# NOTE: The Docker socket is mounted so the worker can spin up + tear down the
# ephemeral sandbox containers (use_sandbox=True). In production, consider a
# dedicated Docker daemon socket with tighter ACLs.

# ── Base ──────────────────────────────────────────────────────────────────────
FROM python:3.12-slim-bookworm

# ── System deps ───────────────────────────────────────────────────────────────
# git      — the agent shells out to git for clone/branch/commit/push
# docker   — CLI needed to manage the sandbox containers (via mounted socket)
# build-essential / libffi-dev — needed to compile some ML dep C extensions
# curl     — downloads the Docker CLI below
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        git \
        curl \
        build-essential \
        libffi-dev \
        libssl-dev \
    && rm -rf /var/lib/apt/lists/*

# Install the Docker CLI (only the client — daemon runs on the host).
# We fetch the static binary to avoid adding the full Docker apt repo. It must
# match the image's architecture: BuildKit (the default builder, which
# `docker compose build` uses) sets TARGETARCH; the legacy builder does not, so
# fall back to the build container's own architecture.
ARG TARGETARCH
RUN arch="${TARGETARCH:-$(dpkg --print-architecture)}" \
    && case "$arch" in \
         amd64) docker_arch=x86_64 ;; \
         arm64) docker_arch=aarch64 ;; \
         *) echo "no Docker CLI download configured for architecture '$arch'" >&2; exit 1 ;; \
       esac \
    && curl -fsSL "https://download.docker.com/linux/static/stable/${docker_arch}/docker-27.3.1.tgz" \
    | tar -xz --strip-components=1 -C /usr/local/bin docker/docker \
    && chmod +x /usr/local/bin/docker

# ── App user (non-root) ───────────────────────────────────────────────────────
# appuser is in no docker group: the image has none, and the GID that owns the
# Docker socket differs from host to host. docker-compose.yml grants socket
# access at run time instead (the worker's group_add, set from DOCKER_GID).
# Its default, 1001, is appgroup below, so keep the two in step.
RUN groupadd --gid 1001 appgroup \
    && useradd --uid 1001 --gid appgroup \
       --shell /bin/bash --create-home appuser

# ── Working directory ─────────────────────────────────────────────────────────
WORKDIR /app

# ── Python dependencies ───────────────────────────────────────────────────────
# Copy requirements first for Docker layer caching.
# The ML deps (sentence-transformers, chromadb, tree-sitter) are large and
# slow to install — caching this layer saves minutes on every rebuild.
COPY requirements.txt .

# Install torch from PyTorch's CPU-only index FIRST, so the later
# `-r requirements.txt` (which pulls sentence-transformers) finds torch already
# satisfied and does not resolve the default GPU build from PyPI.
#
# Why this matters: the default torch wheel drags in the full CUDA stack —
# ~2.7 GB of nvidia-* packages — which is dead weight here. Nothing in this
# project uses a GPU: the only model that runs locally is the MiniLM embedder
# (agent/retrieval.py), on CPU, and the LLMs are all remote API calls.
#
# Applies to EVERY architecture, x86 and arm64 alike. PyPI publishes CUDA
# builds of torch for aarch64 as well (for Grace/GH200-class ARM servers), so
# an ARM host is not automatically CPU-only — measured on this project's arm64
# image: torch 2.13.0+cu130 with 2.9 GB of nvidia-* and 652 MB of triton, for a
# 9.75 GB image. The CPU index carries a 148 MB aarch64 wheel.
#
# Left unpinned the worker image is 9.7 GB; with this it is ~3 GB.
RUN pip install --no-cache-dir \
        --index-url https://download.pytorch.org/whl/cpu \
        torch

RUN pip install --no-cache-dir -r requirements.txt

# Pre-download the default embedding model (EMBED_MODEL's default in
# agent/retrieval.py) so the worker does not download it on its first run.
# This adds ~90 MB to the image.
#
# HF_HOME pins where the Hugging Face cache lives. Without it the cache would
# follow $HOME: this step runs as root and would fill /root/.cache, while the
# worker runs as appuser and reads /home/appuser/.cache, so every new container
# would download the model again. appuser owns the cache, so the worker can add
# what it downloads at run time (another EMBED_MODEL, or a newer revision).
# If the download fails, the build still succeeds and the worker downloads the
# model on first use, which needs network access from the worker.
ENV HF_HOME=/opt/hf-cache
RUN mkdir -p "$HF_HOME" \
    && (python -c "\
from sentence_transformers import SentenceTransformer; \
SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2')" \
        || echo "WARNING: could not pre-download model (will download at runtime)") \
    && chown -R appuser:appgroup "$HF_HOME"

# ── Application source ────────────────────────────────────────────────────────
COPY agent/     ./agent/
COPY workers/   ./workers/
COPY db/        ./db/
COPY app/       ./app/
COPY alembic.ini .

# ── Workspace root and embedding cache ────────────────────────────────────────
# The agent clones repos into /var/agent/workspaces. docker-compose.yml
# bind-mounts it from the host at the same path, which the sandbox needs: the
# host's daemon starts each sandbox container and resolves its workspace mount
# on the host.
#
# The embedding cache (agent/retrieval.py) defaults to agent/.embedding_cache
# next to the code, i.e. inside /app, which appuser cannot write (see
# Ownership below), so the image gives it a directory of its own. It lives in
# the container: recreating the container empties it. docker-compose.yml
# passes the same path as its default, because compose hands a setting left
# blank in .env to the container as an empty string, which would replace this
# value, and the code reads an empty value as unset.
ENV EMBEDDING_CACHE_DIR=/var/agent/embedding-cache
RUN mkdir -p /var/agent/workspaces "$EMBEDDING_CACHE_DIR" \
    && chown appuser:appgroup /var/agent/workspaces "$EMBEDDING_CACHE_DIR"

# ── Git identity ──────────────────────────────────────────────────────────────
# Not used by the agent's own git: agent/github.py runs git with
# GIT_CONFIG_NOSYSTEM=1 and GIT_CONFIG_GLOBAL=/dev/null, so it never reads
# this, and commits with the identity configure_identity writes into each
# clone's .git/config. This one is for the git processes in the container that
# do read the system config, so that `git commit` works there too: a
# repository's own tests committing in repositories they create, when they run
# in the worker (sandbox off), and an operator's `docker exec` shell. It goes
# in the system config, /etc/gitconfig: this step runs as root, so --global
# would write /root/.gitconfig, and appuser (HOME /home/appuser) never reads
# that.
# No safe.directory: appuser clones every workspace itself, so git's ownership
# check passes, and `safe.directory '*'` would turn that check off everywhere.
RUN git config --system user.email "auto-swe-agent@users.noreply.github.com" \
    && git config --system user.name "auto-swe-agent"

# ── Ownership and hardening ───────────────────────────────────────────────────
# /app stays root-owned and read-only for appuser, so code that runs as appuser
# (the repository's tests and the code they import, in a run without the
# sandbox) cannot edit the agent code that later runs execute: a restarted
# worker, and the pool children it recycles (--max-tasks-per-child), load
# modules from /app as they need them. COPY keeps the build context's
# permission bits, and a checkout can contain group- or world-writable files,
# so those write bits are removed here. Python simply skips writing .pyc
# caches where it cannot write.
RUN chmod -R go-w /app

# appuser's home stays writable, and two things there would otherwise run in
# the worker's own later processes:
#   PYTHONNOUSERSITE=1  turns off Python's user site-packages: a .pth file or a
#                       usercustomize module under ~/.local runs in every new
#                       Python process, such as the worker after a restart and
#                       the healthcheck below.
#   DOCKER_CONFIG       points the docker CLI at a root-owned directory holding
#                       an empty configuration instead of ~/.docker, whose
#                       contexts choose the daemon the sandbox's docker
#                       commands talk to, and whose CLI plugins it can run.
ENV PYTHONNOUSERSITE=1 \
    DOCKER_CONFIG=/etc/docker-cli
RUN mkdir -p "$DOCKER_CONFIG" \
    && echo '{}' > "$DOCKER_CONFIG/config.json"

# Execute-only copies of dash and env, owned by root: appuser can run them but
# not read them. The healthcheck below starts from them; see there for why.
RUN install -m 0711 /bin/dash /usr/local/bin/healthcheck-sh \
    && install -m 0711 /usr/bin/env /usr/local/bin/healthcheck-env

# None of this makes a worker container trustworthy again once untrusted code
# has run in it without the sandbox (any run with USE_SANDBOX=false, or one let
# through by ALLOW_UNSANDBOXED_RUNS=true): that code can still have changed
# appuser's home (git's global config, shell startup files), /tmp, the Hugging
# Face cache and the embedding cache, and left processes running. Recreate the
# container before trusting it again:
#   docker compose up -d --force-recreate worker
USER appuser

# ── Healthcheck ───────────────────────────────────────────────────────────────
# Check that the Celery worker is alive by running `celery inspect ping`.
#
# No --destination on purpose. The previous version used `celery@$$HOSTNAME`,
# but in sh `$$` is the shell's PID, so that expanded to something like
# `celery@131HOSTNAME` — a node that never exists. The check therefore failed
# every time and the container sat permanently "unhealthy" while the worker was
# in fact running fine. A healthcheck that can only ever fail is worse than
# none: it trains you to ignore the status.
#
# Without --destination, `inspect ping` broadcasts and any responding worker
# yields "pong", which is exactly the question being asked — is this container's
# worker alive and reachable through the broker.
#
# Docker starts the check with the container's full environment, which holds
# every secret, and any process running as appuser can read
# /proc/<pid>/environ of an ordinary process of appuser's (the non-dumpable
# flag in workers/__init__.py covers only the worker's own processes). So the
# two programs that run with that environment, one after the other in one
# process, are the execute-only copies of dash and env made above. A process
# that execs a binary its user cannot read is made non-dumpable by the kernel
# before its environment can be read, so no appuser process can read it (nor
# the process's memory) while they run. Exec form, so Docker starts the copy
# of dash itself rather than a /bin/sh -c around it; its `exec` turns it into
# the copy of env, which starts the probe (sh, celery and grep, ordinary
# processes) with only what celery needs to load the app and reach the
# broker. REDIS_URL is passed only if the container sets it, so the probe
# uses the same broker as the worker either way; for that moment its value is
# on env's command line, which any process can read (the one
# docker-compose.yml sets holds no password). PYTHONNOUSERSITE is repeated
# because env -i drops the image's value.
# No set-ID bit or capability is involved: the copies grant nothing, and
# no-new-privileges does not undo this. It relies on the host's
# fs.suid_dumpable being 0 (the default) or 2 (as Ubuntu's apport sets it);
# with 1 the process is readable again. Root in the container reads anything.
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
    CMD ["/usr/local/bin/healthcheck-sh", "-c", \
         "exec /usr/local/bin/healthcheck-env -i PATH=\"$PATH\" HOME=/tmp LANG=\"$LANG\" \
          PYTHONNOUSERSITE=1 PYTHONPATH=/app ${REDIS_URL+\"REDIS_URL=$REDIS_URL\"} \
          sh -c 'celery -A workers inspect ping --timeout 5 2>/dev/null | grep -q pong || exit 1'"]

# ── Entrypoint ────────────────────────────────────────────────────────────────
# --concurrency=2: run 2 parallel tasks per container. Each task is a full
#   clone+index+ReAct run, so 2 is a sensible default. Under docker-compose
#   the worker's `command:` replaces this CMD, so change the number there or
#   in a docker-compose.override.yml. No environment variable changes it: the
#   explicit flag wins over Celery's CELERY_WORKER_CONCURRENCY.
# --max-tasks-per-child=10: recycle the worker process every 10 tasks to
#   prevent slow memory leaks from the ML models accumulating over time.
CMD ["celery", "-A", "workers", "worker", \
     "--loglevel=info", \
     "--concurrency=2", \
     "--max-tasks-per-child=10"]
