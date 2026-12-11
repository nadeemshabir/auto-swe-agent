<div align="center">

# Auto-SWE Agent

### Open a GitHub issue. Get a pull request back.

A self-hosted AI software engineer for Python repositories. It reads the issue,
finds the code that matters, writes a fix with tests, gets it reviewed by a second
agent, and opens a pull request that explains itself.

<p>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue.svg"></a>
  <img alt="Python 3.12" src="https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white">
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white">
  <img alt="Celery and Redis" src="https://img.shields.io/badge/Celery%20%2B%20Redis-37814A?logo=celery&logoColor=white">
  <img alt="PostgreSQL" src="https://img.shields.io/badge/PostgreSQL-4169E1?logo=postgresql&logoColor=white">
  <img alt="Docker Compose" src="https://img.shields.io/badge/Docker%20Compose-2496ED?logo=docker&logoColor=white">
  <img alt="Claude or Gemini" src="https://img.shields.io/badge/LLM-Claude%20%7C%20Gemini-8A2BE2">
</p>

<p>
  <a href="#see-it-work"><b>Demo</b></a> ·
  <a href="#how-it-works"><b>How it works</b></a> ·
  <a href="#features"><b>Features</b></a> ·
  <a href="#quick-start"><b>Quick start</b></a> ·
  <a href="#the-sandbox"><b>Sandbox</b></a> ·
  <a href="docs/how-it-works.md"><b>Deep dive</b></a>
</p>

</div>

---

## See it work

A real bug in a real expression parser: `2^3^2` returned **64** instead of **512**,
because the parser treated `^` as left-associative. Nobody pointed the agent at the
cause. It worked it out from the symptom.

<table>
  <tr>
    <td width="50%" valign="top">
      <b>1. The Planner diagnoses it.</b><br>
      Seconds after the issue is filed, it names the file and the root cause:
      the operator's associativity in the Pratt parser.<br><br>
      <img src="docs/images/issue-43-planner-diagnosis.png" alt="Planner diagnosis posted on the issue">
    </td>
    <td width="50%" valign="top">
      <b>2. The Coder fixes it and opens a PR.</b><br>
      Edits, runs the tests, iterates until green, then reports what the run cost.<br><br>
      <img src="docs/images/issue-43-pr-opened.png" alt="Agent comment linking the pull request">
      <br><br>
      <b>3. Merge-ready.</b> One commit, checks passing.<br>
      <b>12 steps · 111k tokens · $0.04</b>
    </td>
  </tr>
</table>

<p align="center">
  <img src="docs/images/pr-44-agent-fix.png" alt="The pull request opened by the agent" width="90%">
</p>

> On this run the Reviewer's reply couldn't be parsed. Instead of quietly passing
> the change, the agent opened the PR with a visible *"review unavailable, please
> review manually"* banner. A missing review is never presented as a passed one.

<details>
<summary><b>It handles feature requests too</b> (click to expand)</summary>
<br>
<img src="docs/images/issue-41-feature-request.png" alt="Planner response to a feature request" width="80%">
</details>

---

## How it works

```mermaid
flowchart LR
    I([GitHub issue]) -->|signed webhook| G[FastAPI gateway]
    G -->|queue| W[Celery worker]
    W --> C[Clone, branch, locate, map, index]
    C -->|baseline test run| P[Planner]
    P -->|plan posted on issue| K[Coder]
    K --> V[Verification test run]
    V -->|diff + verdict| R[Reviewer]
    R -->|request changes| K
    R -->|approve or rounds used up| PR([Pull request])
    C -. baseline .-> S[(Optional sandbox)]
    K -. run_tests .-> S
    V -.-> S
    G -.-> DB[(PostgreSQL)]
    W -.-> DB
```

| Stage | What happens |
|---|---|
| **Gateway** | Verifies the HMAC signature, drops duplicate deliveries, checks the repo allowlist, queues the run, replies `202` |
| **Worker** | Clones the repo, creates `agent/issue-N`, pulls exact file:line locations out of the issue, builds a ranked structural map of the repo, indexes the code for semantic search, and runs the test suite once as a baseline |
| **Planner** | Reads the issue with that context, most trusted first; posts its understanding, root-cause hypothesis and plan on the issue |
| **Coder** | A tool-using loop (semantic search, grep, read, edit, run tests) that iterates until the model says the fix is done or the budget runs out |
| **Verify** | The orchestrator runs the suite itself and classifies the result against the baseline: passed, regression, pre-existing failure, no tests, and so on |
| **Reviewer** | Reads the diff and the verification output in a fresh context. By default it reviews at most twice, so it can send the change back to the Coder once, with feedback. A concern a test could settle must come back with a new test |
| **Ship** | Commits, pushes, opens a PR with the verification verdict, the Coder's before/after test output and each review concern labelled with what was checked; links it to the issue, cleans up |

Every plan, tool call and review is stored in Postgres and readable at
`GET /runs/{id}/steps`. Each is written when the agent that produced it
returns, so the Coder's steps arrive together when its run ends; the worker
log shows each stage as it starts.

**[Read the full walkthrough →](docs/how-it-works.md)**

<details>
<summary><b>Full sequence diagram</b></summary>

```mermaid
sequenceDiagram
    autonumber
    participant GH as GitHub
    participant API as FastAPI gateway<br/>(app/main.py)
    participant W as Celery worker<br/>(workers/tasks.py)
    participant DB as PostgreSQL
    participant WS as Workspace<br/>(git, locate, map, index)
    participant T as Test runs<br/>(sandbox, or worker if off)
    participant PL as Planner
    participant CO as Coder
    participant RV as Reviewer

    GH->>API: issue event (HMAC-signed webhook)
    API->>API: verify signature
    API->>DB: record delivery, drop duplicates
    API->>API: actionable issue? repo in allowlist?
    API->>W: run_issue(repo, issue, use_sandbox, run_id) via Redis
    API-->>GH: 202 Accepted
    W->>DB: insert run (running), skip if one is already active
    break repo not in AGENT_REPO_ALLOWLIST
        Note over W: ends as repo_not_allowed before touching the repo
    end
    W->>GH: fetch the issue
    break sandbox off while the worker can reach Docker
        W->>GH: comment sandbox_required, nothing was run
    end
    W->>GH: comment "on it"
    W->>WS: clone, create branch agent/issue-N
    opt use_sandbox
        W->>T: start container (no network, read-only, non-root)
    end
    W->>WS: exact locations, repo map, semantic index
    W->>T: baseline test run
    W->>PL: issue + exact locations + repo map
    PL->>WS: retrieve code
    PL-->>W: plan
    W->>DB: planner step
    W->>GH: comment the plan
    W->>CO: task + plan
    loop tool calls until done or budget spent
        CO->>WS: search, grep, read, edit
        CO->>T: run_tests
    end
    CO-->>W: result
    W->>DB: coder steps
    opt the Coder produced a fix
        W->>T: verification run, compared with the baseline
        loop up to MAX_REVIEW_ROUNDS reviews
            W->>WS: freeze sandbox, capture diff
            W->>RV: diff + verification verdict
            RV-->>W: approve or request changes
            W->>DB: review step
            opt changes requested and a round left
                W->>CO: feedback
                CO->>T: run_tests
                W->>T: verification run again
            end
        end
        W->>WS: freeze sandbox, check for unreviewed changes or commits
        W->>GH: commit, push, open or update the PR
    end
    W->>GH: comment the result on the issue
    W->>T: remove the container (sandbox only)
    W->>WS: drop the index, delete the workspace
    W->>DB: final status, PR URL, cost
    Note over T: baseline and verification runs need VERIFY_TESTS (on by default)
```

</details>

---

## Features

<table>
  <tr>
    <td width="50%" valign="top">
      <h4>Understands the codebase</h4>
      Localization layered by trust: exact locations taken from the issue's
      traceback and the identifiers it names, a PageRank-ranked structural
      repo map, grep, and finally local semantic search over Python,
      JavaScript/TypeScript, Go, Java, Rust, C/C++ and Ruby. The first two
      don't rely on anything in the repo being named helpfully.
    </td>
    <td width="50%" valign="top">
      <h4>Three agents, three jobs</h4>
      Planner, Coder and Reviewer each get their own model. Plan and review with a
      strong one; run the expensive coding loop on a cheap one.
    </td>
  </tr>
  <tr>
    <td valign="top">
      <h4>Claude or Gemini</h4>
      Pick the provider and model per role in <code>.env</code>. Adding another
      provider means implementing one small interface.
    </td>
    <td valign="top">
      <h4>Cost limits</h4>
      One budget (dollars, tokens, model calls) is shared by all three agents,
      and a wall-clock limit covers the whole run. Each agent checks the budget
      before every model call and stops cleanly when it runs out, so only the
      call that crosses a token or dollar cap can overshoot it. When the
      budget rules out a review, the PR says so.
    </td>
  </tr>
  <tr>
    <td valign="top">
      <h4>Survives model failures</h4>
      If the configured model fails, the Planner, Coder and Reviewer each retry
      once on the provider's fallback model, when that is a different model
      and the budget allows, and say so on the issue. The Coder keeps its
      conversation and its edits through the switch.
    </td>
    <td valign="top">
      <h4>Safe to point at GitHub</h4>
      Signed webhooks, a repo allowlist that the gateway and the worker both
      enforce, a token-protected manual trigger that is off until configured
      and rate limited, and de-duplication so a retried webhook never opens two
      PRs. Webhook-triggered runs are not rate limited, so anyone who can open
      an issue on an allowlisted repo can start one; the per-run budget limits
      what each one costs.
      <a href="docs/deployment.md#62-webhook-runs-are-not-rate-limited">Details.</a>
    </td>
  </tr>
  <tr>
    <td valign="top">
      <h4>Full audit trail</h4>
      Every run and every step is stored and readable over a small REST API.
    </td>
    <td valign="top">
      <h4>Optional sandbox</h4>
      Run every test run (the baseline, the Coder's and the verification
      runs) in a locked-down, network-less container that is paused between
      commands. Needed for repositories you don't trust.
      <a href="#the-sandbox">More below.</a>
    </td>
  </tr>
  <tr>
    <td valign="top">
      <h4>Independent verification</h4>
      The orchestrator runs the suite itself — before planning (baseline) and
      after coding — and the PR reports <i>passed / regression / pre-existing
      failure</i>. A review concern that a test could settle must come back
      with a new test, and the PR flags it when none was added. The verdict
      never rests on the agent's word.
    </td>
    <td valign="top">
      <h4>Built to be measured</h4>
      An eval harness (<code>eval/harness.py</code>) runs the production
      pipeline on 15 small cases and scores each run against hidden tests the
      agents never see, tracking resolution rate, false completions, the
      Reviewer's verdict and cost per resolved issue, with planner, reviewer
      and retrieval ablations. The first full run resolved all 15, with no
      false completions, at about $0.05 per resolved issue.
      <a href="#evaluation">More below.</a>
    </td>
  </tr>
</table>

---

## Quick start

**You need:** Docker with Compose, a GitHub token, and a Gemini or Anthropic API key.

**1. Configure**

```bash
git clone https://github.com/nadeemshabir/auto-swe-agent.git
cd auto-swe-agent
cp .env.example .env        # then fill it in
```

| Variable | What it is |
|---|---|
| `GEMINI_API_KEY` or `ANTHROPIC_API_KEY` | Your LLM key. Set `LLM_PROVIDER` and `LLM_MODEL` to match: `.env.example` is set up for Gemini (`gemini-3.5-flash`); for Anthropic, e.g. `LLM_PROVIDER=anthropic` and `LLM_MODEL=claude-opus-4-8`. A blank `LLM_MODEL` means the provider's default model, and one that names the other provider's model is ignored, with a warning in the worker log |
| `GITHUB_TOKEN` | Reads issues, pushes branches, opens PRs. Needs write access to contents, pull requests and issues, plus webhooks for `scripts/setup_webhook.sh` (step 3) |
| `GITHUB_WEBHOOK_SECRET` | Any random string; GitHub signs every delivery with it |
| `AGENT_REPO_ALLOWLIST` | The `owner/name` repos the agent may touch, comma-separated |
| `AGENT_API_TOKEN` | Protects the manual trigger endpoint |

**2. Start the stack**

On a Linux host, first create the directory the worker clones repos into and
give it to the worker's user (uid 1001):

```bash
sudo mkdir -p /var/agent/workspaces && sudo chown 1001:1001 /var/agent/workspaces
```

`docker-compose.yml` bind-mounts this host directory into the worker at the
same path, which the sandbox relies on. A directory Docker creates on its own
belongs to root, and every run then fails at the clone. If the sandbox stays
off, `WORKSPACES_HOST_DIR` can name another host directory; prepare that one
the same way. Details: [docs/deployment.md §7](docs/deployment.md#7-rebuilding-from-scratch).

```bash
docker compose up --build -d
curl localhost:8000/readyz      # {"status":"ready","redis":"ok","db":"ok","sandbox":"off"}
```

The first build takes a few minutes; it downloads a small embedding model.

**3. Connect GitHub**

```bash
ngrok http 8000                 # gives you https://<id>.ngrok-free.app

bash scripts/setup_webhook.sh --repo owner/name --url https://<id>.ngrok-free.app
bash scripts/setup_webhook.sh --repo owner/name --ping     # expect 204
```

The script creates the webhook for you. Re-run it after an ngrok restart and it
updates the existing hook rather than adding another. It also takes `--list` and
`--delete`.

**4. Open an issue** on an allowlisted repo, or label an existing one. The agent
acknowledges it within seconds, posts its plan once the repo is indexed and the
baseline tests have run, and then opens the PR.

<details>
<summary><b>Trigger a run without webhooks</b></summary>

```bash
curl -X POST localhost:8000/runs \
  -H "X-Agent-Token: $AGENT_API_TOKEN" -H "Content-Type: application/json" \
  -d '{"repo": "owner/name", "issue_number": 42}'
```

Add `"use_sandbox": true` to the body to run this one in the sandbox. It needs
the sandbox's setup: the image, and `DOCKER_GID` so that the worker can use
the Docker socket ([The sandbox](#the-sandbox)). While the worker has that
access, every run without the sandbox, webhook runs included, is refused
(`sandbox_required`), and while `USE_SANDBOX=true`, `"use_sandbox": false` is
refused with `400`. `ALLOW_UNSANDBOXED_RUNS=true` lifts both refusals.
</details>

<details>
<summary><b>Watch a run</b></summary>

```bash
docker compose logs -f worker              # live, stage by stage
curl localhost:8000/runs                   # recent runs
curl localhost:8000/runs/<run_id>          # status, PR link, cost
curl localhost:8000/runs/<run_id>/steps    # every plan, tool call and review
```
</details>

<details>
<summary><b>Configuration reference</b></summary>
<br>

| Variable | Default | Effect |
|---|---|---|
| `PLANNER_MODEL` · `CODER_MODEL` · `REVIEWER_MODEL` | `LLM_MODEL` | Model per agent; `*_PROVIDER` picks the provider per agent |
| `MAX_USD` | `5.0` | Spend cap per run, shared by all three agents |
| `MAX_TOTAL_TOKENS` | `500000` | Token cap per run |
| `MAX_STEPS` | `30` | Cap on model calls per run, counted across all three agents |
| `MAX_WALLCLOCK_S` | `1800` | Time limit per run, in seconds |
| `COMMENT_ON_START` | `true` | Acknowledge the issue and post the plan on it before coding |
| `USE_SANDBOX` | `false` | Run every test run of the target repo in the sandbox container ([The sandbox](#the-sandbox)) |
| `DOCKER_GID` | unset | The group that owns the host's Docker socket (`stat -c %g /var/run/docker.sock`), added to the worker so that it can start sandbox containers. That access is root on the host: set it only with `USE_SANDBOX=true` |
| `ALLOW_UNSANDBOXED_RUNS` | `false` | Lets repository tests run in the worker in the two cases that are otherwise refused: a run without the sandbox while the worker can reach a Docker daemon, and `"use_sandbox": false` on `POST /runs` while `USE_SANDBOX=true`. Leave it off |
| `VERIFY_TESTS` | `true` | Run the test suite before planning and after coding, report the verdict in the PR, and check that testable review concerns gained tests |
| `REPO_MAP_TOKENS` | `1500` | Size of the structural repo map given to the Planner and Coder |
| `EMBED_MODEL` | `all-MiniLM-L6-v2` | Embedding model for semantic search; set `EMBED_TOKEN_LIMIT` to its window. A model that ships its own modelling code is refused unless `EMBED_TRUST_REMOTE_CODE=true`, which runs that code in the worker. See [docs/retrieval.md](docs/retrieval.md#embedding-model) |

Settings are read once at startup. After editing `.env`, run
`docker compose up -d --force-recreate api worker`. Compose hands the
settings to the containers through the `x-agent-env` block of
`docker-compose.yml`, and a blank or missing value means the default. See
[docs/deployment.md §4.1](docs/deployment.md#41-config-only--env).
</details>

---

## The sandbox

By default (`USE_SANDBOX=false`), the target repo's tests run inside the worker
container as its user, with the agent's tokens and keys stripped from their
environment. That is for repositories you trust ([Security](#security) below).
For code you didn't write, turn on the sandbox: every test run (the baseline
before planning, the Coder's `run_tests` and the verification runs) then
happens in a throwaway container where

| | |
|---|---|
| **No network** | Tests can't send your tokens anywhere |
| **Read-only root filesystem** | Only the run's checkout and a small `/tmp` are writable |
| **Not root** | All Linux capabilities dropped, no privilege escalation |
| **Resource limits** | CPU, memory and process caps |
| **`.git` hidden** | Test code can't plant git hooks or config that would run outside the sandbox |
| **Paused between commands** | Nothing a test leaves running can touch the checkout while the worker diffs or commits it |

The sandbox starts right after the clone. If it can't start, the run ends as
`sandbox_error` before any of the repo's code has run.

```bash
bash docker/build-sandbox.sh      # builds auto-swe-sandbox:latest
stat -c %g /var/run/docker.sock   # the group that owns the Docker socket
# in .env: USE_SANDBOX=true and DOCKER_GID=<that number>
docker compose up -d --force-recreate api worker
curl localhost:8000/readyz        # ... "sandbox":"on"
docker exec auto-swe-worker docker version   # must print a Server section
```

> **Note:** with no network the sandbox can't install anything, so add the target
> repo's test dependencies to [`docker/sandbox.Dockerfile`](docker/sandbox.Dockerfile).
> `DOCKER_GID` gives every process in the worker the host's Docker socket,
> which is root on the host, so set it only together with `USE_SANDBOX=true`.
> With the sandbox off, the worker refuses a run before cloning anything while it
> can reach a Docker daemon (status `sandbox_required`), unless
> `ALLOW_UNSANDBOXED_RUNS=true`. That includes a host whose socket happens to
> belong to group 1001, the worker user's own group, which the worker has even
> without `DOCKER_GID`.

### Security

With `USE_SANDBOX=false`, the target repo's tests, and the code the Coder
wrote, run in the worker container as its user, so point that setup only at
repositories you trust. Some protections still hold there: the tests'
environment has the agent's tokens, keys and database and Redis URLs removed;
the worker's own processes are non-dumpable, so test code can't read their
environment through `/proc`; the agent's code in `/app` is read-only; host-side
git runs no repository hooks and reads no system or global git config; and,
unless `ALLOW_UNSANDBOXED_RUNS=true`, the worker won't run tests at all while
it can reach a Docker daemon. None of that is a boundary. The tests have the
network, including Redis (which has no password) and Postgres; they can read
other runs' checkouts; and they can leave a process behind that reads the
GitHub credential while git pushes, commits to the agent's branch (the PR
names such commits, as a check rather than a guarantee) or affects later runs
until the worker container is recreated. For anything else, turn the sandbox
on. Details and the threat model:
[docs/sandbox.md](docs/sandbox.md#security-model).

---

## Deploy it

The same Compose stack runs on one small cloud VM, with Caddy in front for
automatic HTTPS. The reference deployment is an Azure B2pls_v2 (2 vCPU, 4 GB,
ARM) for about **$16 a month**.

<p align="center">
  <img src="docs/images/azure-resources.png" alt="Azure resources for the deployment" width="85%">
</p>

[docs/deployment.md](docs/deployment.md) covers the setup, why a VM rather than a
container platform, and every problem hit along the way.

---

## Project layout

```
app/            FastAPI gateway: webhooks, manual trigger, read API
workers/        Celery task that runs the whole pipeline for one issue
agent/          planner, loop (Coder), reviewer, localize (exact locations),
                repomap (structural map), retrieval + languages (semantic index),
                sandbox, GitHub, LLM providers
db/             SQLAlchemy models and Alembic migrations
docker/         api, worker and sandbox images
scripts/        webhook setup, Postgres setup, provider smoke test
tests/          integration tests (no API keys needed)
eval/           eval harness, fixture cases with hidden tests, the tool that
                makes their obfuscated twins, retrieval probes
docs/           design docs for every component
pyproject.toml  package metadata and pytest config ("pip install -e ." installs
                agent, app, db and workers, with deps from requirements.txt)
```

**Run the tests:**

```bash
pip install -r requirements.txt
python -m pytest tests/ -q        # about 700 tests, no API key needed
```

The tree-sitter grammars for languages other than Python (pinned in
`requirements.txt`) are optional; without them the 7 multi-language tests are
skipped.

---

## Evaluation

`eval/harness.py` runs the Planner, Coder and Reviewer on small fixture
repositories in `eval/cases/` and scores each run with hidden tests the agents
never see. It follows the production pipeline stage by stage, with the same
code context, the same review loop and the same verification runs, and a
parity test keeps the two from drifting. It reports the resolution rate, false
completions (the agent said it was done but the hidden tests fail) and the cost
per resolved issue, and records the Reviewer's verdict and each stage's
provider and model; `--no-planner`, `--no-reviewer` and `--no-retrieval`
switch a stage off for ablations. It calls the configured models, so it needs
an API key:

```bash
python -m eval.harness --json results.jsonl    # every case, all stages on
```

There are 15 cases: eleven bugs and feature requests with descriptive names,
and four obfuscated twins of them with meaningless names. The cases, the
metrics, the planned experiments and the retrieval probes are described in
[docs/evaluation.md](docs/evaluation.md).

### Results

One full run on 2026-12-11, every stage on. The Planner and the Reviewer ran
on `gemini-3.1-pro-preview`, the Coder on `gemini-3.5-flash`, and retrieval
used `all-MiniLM-L6-v2`.

| Resolved | False completions | Cost per resolved issue | Total cost | Median time per case |
|:---:|:---:|:---:|:---:|:---:|
| **15 / 15** | **0** | **$0.048** (median case $0.040) | $0.73 | 38 s |

- **Every case got a real review**, and the Reviewer approved all 15 in the
  end. In two cases, `cross-module-bug` and `traceback-issue-obfuscated`, it
  first asked for changes. The Coder ran again and the second review
  approved. These two were also the most expensive cases, at about $0.10 each.
- **No stage fell back** to another model.
- **Meaningless names cost nothing here.** All four obfuscated twins resolved,
  as their named cases did, for about the same total cost ($0.20 against
  $0.21).

<details>
<summary>Per case</summary>

| Case | Model calls | Review rounds | Cost | Time |
|---|---:|---:|---:|---:|
| `cross-module-bug` | 26 | 2 | $0.099 | 83 s |
| `cross-module-bug-obfuscated` | 10 | 1 | $0.038 | 33 s |
| `empty-input-crash` | 10 | 1 | $0.024 | 24 s |
| `feature-request` | 10 | 1 | $0.063 | 54 s |
| `misleading-issue` | 10 | 1 | $0.048 | 42 s |
| `misleading-issue-obfuscated` | 10 | 1 | $0.043 | 38 s |
| `pagination-obfuscated` | 10 | 1 | $0.025 | 28 s |
| `pagination-offbyone` | 10 | 1 | $0.027 | 30 s |
| `regression-trap` | 10 | 1 | $0.040 | 41 s |
| `stale-cache` | 10 | 1 | $0.035 | 37 s |
| `string-parsing` | 10 | 1 | $0.052 | 44 s |
| `ticket-labels` | 13 | 1 | $0.034 | 36 s |
| `traceback-issue` | 10 | 1 | $0.036 | 37 s |
| `traceback-issue-obfuscated` | 22 | 2 | $0.098 | 82 s |
| `wrong-exception` | 14 | 1 | $0.064 | 56 s |

Model calls count the Planner, Coder and Reviewer together. Time is wall
clock and includes indexing and every test run.

</details>

**Read this as an end-to-end check, not a benchmark.** Each case is a
repository of 12 to 55 lines of standard-library Python, so 15/15 shows that
the pipeline works on small, clear issues. It says nothing about a large
codebase. It is a single run, and model output varies between runs. The
ablations and model comparisons (E1–E6) have not been run yet, so this run
does not show what the Planner, the Reviewer or retrieval each add.

---

## Limitations and roadmap

- **Python-first.** Tests run through pytest, and the location lookup
  (tracebacks, named identifiers) and the repo map read Python only. Semantic
  search also indexes JavaScript, TypeScript, Go, Java, Rust, C, C++ and Ruby,
  and `search_code` greps any file, so a repo in another language gets
  semantic and text search but no exact locations or structural map, and only
  pytest suites are run.
- **The sandbox needs the target repo's dependencies** baked into its image.
- **The read API has no authentication.** `GET /runs` and the step traces,
  which include code the agent read and wrote, are open to anyone who can
  reach the API. Compose binds it to localhost; a proxy that exposes it should
  keep those paths private for private repositories. See
  [docs/persistence.md §5](docs/persistence.md#5-rest-query-api-appmainpy).
- **The evaluation is small and easy.** The one published run resolved all
  15 cases, but each case is a tiny standard-library repository, it was a
  single run, and the ablations have not been run. See
  [Evaluation](#results).

### What's next

- **Run the experiments.** Repeat the ablations and model comparisons (E1–E6)
  to measure what each stage adds. Plan and commands:
  [docs/evaluation.md](docs/evaluation.md#experiments).
- **Harder eval cases.** Fifteen small Python cases are too few for stable
  rates, and too easy now that a full run resolves all of them. A subset of
  SWE-bench would also allow comparison with other agents.
- **CI failure recovery.** When checks fail on the agent's own PR, read the
  failing log and push a fix. Today a run ends once its PR is open.
- **Answer PR review comments** by feeding them back to the Coder, the way the
  Reviewer's feedback is now. Today the webhook acts only on issue events.
- **Context compaction.** The Coder's message history only grows and is
  re-sent with every call, so a long run spends a growing share of its token
  cap (`MAX_TOTAL_TOKENS`) on earlier turns, and the caps are the only guard
  against outgrowing the model's context window. Summarising older turns would
  leave more of the budget for real work.
- **Optional plan approval:** post the plan, then start coding only after a
  maintainer approves it.
- **Prove each review concern.** The PR shows whether the suite gained tests
  in the review round, not that a new test covers the concern. The next step
  is to run each new test against the code from before the fix and require it
  to fail there.
- **A repo map for other languages.** The structural map reads Python only; it
  could use the tree-sitter grammars that semantic search already loads
  (`agent/languages.py`).

**Open questions**

- **Isolating the Docker socket.** The worker needs the host's Docker socket
  to start sandbox containers (`DOCKER_GID` grants it), and that access
  amounts to root on the host for every process in the worker container. See
  [docs/sandbox.md](docs/sandbox.md#security-model).
- **The lockout after a worker crash.** The redelivered task stands down
  instead of retrying the run, and the issue accepts no new run until the
  crashed one is older than `MAX_WALLCLOCK_S` plus five minutes (35 minutes by
  default). See [docs/persistence.md §4](docs/persistence.md#4-idempotency--webhook-deduplication).

---

## Documentation

| Doc | Covers |
|---|---|
| **[how-it-works.md](docs/how-it-works.md)** | **Start here.** The whole system end to end, and why it is built this way |
| [workflow_webhook_to_pr.md](docs/workflow_webhook_to_pr.md) | Every stage of a run, with code references |
| [retrieval.md](docs/retrieval.md) | How the agents find code: exact locations, the repo map, grep, semantic indexing and search, and the choice of embedding model |
| [loop.md](docs/loop.md) | The Coder's tool-using loop |
| [github.md](docs/github.md) | Issue intake, branches, PRs |
| [sandbox.md](docs/sandbox.md) | The execution sandbox, and the security model: what runs where and what it can reach |
| [persistence.md](docs/persistence.md) | Database schema and idempotency |
| [llm-provider-abstraction.md](docs/llm-provider-abstraction.md) | Pluggable Claude/Gemini providers |
| [deployment.md](docs/deployment.md) | Running it on a server |
| [evaluation.md](docs/evaluation.md) | How the pipeline is measured: the harness, the cases and the planned experiments |

---

## Contributing

Issues and pull requests are welcome. Run the test suite before opening a PR, and
for anything larger than a small fix, open an issue first so we can agree on the
approach.

## License

[MIT](LICENSE) © 2026 Nadeem Shabir Mir

<div align="center">
<br>
<sub>Built by Nadeem, a final-year B.Tech student at IIT Bombay, looking for a
full-time role in ML/AI engineering.</sub>
</div>
