# Code Localization and Retrieval

How the agents find the code an issue is about. Four mechanisms are layered by how far each can be trusted, and embedding search, once the backbone, is now the last and optional layer. [Why this order](#why-this-order) gives the evidence for that order, [Embedding model](#embedding-model) the choice of model and how to switch it, and [evaluation.md](evaluation.md#retrieval-probes) the probe measurements behind the retrieval fixes.

---

## The layers at a glance

| Trust | Layer | Code | Given to | Works when names are meaningless? |
|---|---|---|---|---|
| 1 | Exact locations | [`agent/localize.py`](../agent/localize.py) | Planner | Yes |
| 2 | Structural repo map | [`agent/repomap.py`](../agent/repomap.py) | Planner and Coder | Yes |
| 3 | Exact-text search | `search_code` tool in [`agent/loop.py`](../agent/loop.py) | Coder | Only for text already known |
| 4 | Semantic retrieval | [`agent/retrieval.py`](../agent/retrieval.py) | Planner, and the Coder's `retrieve_context` tool | Degrades |

Behind all four sits test execution: the Coder's Red→Green runs and the orchestrator's independent verification run ([how-it-works.md](how-it-works.md#step-6-independent-verification-workerstaskspy)), the one signal that naming cannot fool.

### Why this order

Embedding search used to be the backbone: before the redesign, the Planner saw the issue and the chunks retrieved for it and nothing else, and a failed index ended the run as `index_error`. Two probes in `eval/` tested that design (how to run them, and their numbers, are in [evaluation.md](evaluation.md#retrieval-probes)):

- **Similarity search held up better than its reputation.** What gets embedded is a chunk's code, body and docstring included, not just its name, so a bad name does not hide what the body does and an exact name still matches the chunk that contains it. In `eval/fixtures/badly_named/`, the meaninglessly named `zorblat` is the top hit for "split a list into fixed size pages", and four of five identifiers looked up by name across this repository came back at rank 1.
- **Its failures were structural.** The fifth identifier, the constant `MAX_REVIEW_ROUNDS`, was in no chunk at all, because module constants were not chunked; a chunk longer than the model's window was searchable only by its opening part; nothing kept a weak match out of the results; and test chunks crowded out the implementation. Section 4 describes what changed for each, and a rerun of the probe now finds all five identifiers.
- **Bad names bite when the meaning is also outside the window.** `frobnicate_wobble`, in the same fixture, states its purpose only in a comment near its end, past the default model's 256-token window, so a query for that purpose ranks an unrelated email function above it.

Robustness research (CLARC, ICLR 2026) found that every code embedder it tested, code-trained ones included, degrades sharply when identifiers are anonymized. Coding tools checked in December 2026 pointed the same way: Claude Code dropped its vector index for agentic search, Sourcegraph Cody stopped requiring embeddings, Aider ranks a definitions/references graph with personalized PageRank and uses no embeddings (the idea behind `agent/repomap.py`), and Cursor, the counter-example, uses its custom code embedder as one tool beside grep.

So the signals that do not depend on naming come first, exact text comes next, and similarity, once the only load-bearing signal, is now a helper: its snippets come last in the Planner's message, and an indexing failure degrades a run instead of ending it ([When indexing fails](#46-when-indexing-fails)). Test execution judges the result. With meaningless names, layers 1 and 2 and the tests still work while layers 3 and 4 degrade; `eval/cases/pagination-obfuscated/` exists to measure by how much (experiment E3 in [evaluation.md](evaluation.md#experiments)).

### How a run wires them

`run_issue` in `workers/tasks.py` builds three inputs after cloning and branching (and starting the sandbox, when the run has one), before the baseline test run and the Planner: `extract_locations(issue.to_task(), workspace)` produces the KNOWN LOCATIONS block, `build_repo_map(workspace, mention_text=issue.to_task(), token_budget=…)` the map (budget from `REPO_MAP_TOKENS`), and `retrieval.index_repo(workspace)` the semantic index. `issue.to_task()` is the issue rendered as task text: a line naming the issue number and repository, then the title, any labels and the body. Each step is guarded on its own: a failure is logged as a warning and the run continues without that signal.

The Planner's message then carries, in this order, the issue, the KNOWN LOCATIONS, the map and the semantic snippets; empty sections are left out, and its system prompt says to trust locations and structure over similarity. The Coder gets the map once, inside its task (`run_with_plan`); the KNOWN LOCATIONS reach it only through the plan. At cleanup the orchestrator calls `drop_repo(workspace)`.

Other entry points use less of the stack. `search_code` is available to the Coder in all of them.

| Entry point | KNOWN LOCATIONS | Repo map | Semantic index |
|---|---|---|---|
| Webhook pipeline (`workers/tasks.py`) | Planner | Planner and Coder | Built after cloning; a failure is non-fatal |
| CLI (`python -m agent.loop`, Coder only) | — | — | Only with `--auto-index`; an exception from indexing (a missing retrieval dependency, say) ends the run as `index_error`, but a model that cannot load, or is refused, only leaves files out of the index ([When indexing fails](#46-when-indexing-fails)) |
| Eval harness (`eval/harness.py`) | Planner | Planner and Coder | Built unless `--no-retrieval`; a failure is non-fatal, and the case is recorded with `retrieval: false` |

The harness builds all three as `run_issue` does, with the same functions and arguments (`_localize` and `_build_index` in `eval/harness.py`); [evaluation.md](evaluation.md#how-the-harness-differs-from-production) lists where it still differs from production.

---

## 1. Exact locations (`agent/localize.py`)

`extract_locations(issue_text, workspace)` collects the locations an issue states outright, using only the standard library:

- **Traceback frames** (`File "<path>", line N, in fn`). A reporter's path points at their own machine, so it is matched by suffix: the last four, three, two, then one path components are tried against the workspace. A suffix counts only when it is a relative path with no `..` that names a regular file, not a symlink, resolving inside the workspace and outside any `.git` (`_traceback_file`). An absolute path is therefore never used as it stands, and no file outside the workspace is ever listed: the block goes into the Planner's prompt and may reach the issue thread, where it would tell whoever wrote the issue which paths exist on the worker. Frame order is preserved.
- **Named identifiers**: backticked names (`` `paginate` ``, `` `paginate()` ``, dotted `` `Pager.next` ``) and bare `name()` calls in the prose (empty parentheses, and a name of four or more characters starting with a lower-case letter or underscore). The first eight distinct names are grepped through the workspace's `.py` files for a definition (`def name(`, `async def name(`, `class name`, or a module-level `name =`; a dotted name is looked up by its last part), keeping up to five sites per name. The grep walks at most 2,000 `.py` files, skipping junk directories, symlinked and special files and anything that resolves outside the workspace, and reads each through a checked descriptor as the Coder's file tools do ([loop.md](loop.md), *The Tools*): a regular file of at most 1 MB, inside the workspace, outside any `.git` and not on procfs, or it is skipped.

The result is a block headed `=== KNOWN LOCATIONS (exact, extracted from the issue — check these first) ===` with at most 20 `- path:line — reason` lines, or `''` when the issue carries no such signal. It never raises: an error is logged and yields `''`. Self-test: `python -m agent.localize`.

## 2. Structural repo map (`agent/repomap.py`)

`build_repo_map(root, mention_text='', token_budget=1500)` returns a ranked outline of the repository, built with `ast` alone: no embeddings, no network, no tree-sitter.

1. **Tags.** For every `.py` file, its definitions (top-level functions and classes, each class's methods, module-level assignments to plain names) and its references (every name read and every attribute accessed, minus a stop list of generic names such as `self`, `main` and `run`, and names of two characters or fewer). The walk skips the indexer's junk directories and any virtualenv, symlinked and special files, and anything that resolves outside the workspace; files that fail to parse are skipped too.
2. **Graph.** File A gets an edge to file B for each name A references that B defines, weighted √(uses) ÷ (number of files defining the name). Names defined in more than five files are ignored as noise.
3. **Rank.** PageRank (damping 0.85, 40 iterations) personalized by `mention_text`, which in the pipeline is the issue's task text (`issue.to_task()`): a file scores +10 when its file name (or its name without `.py`) appears there, and +2 for each symbol it defines that the text names. Rank then flows from those files along the reference graph. With no mentions the teleport is uniform.
4. **Render.** Files best-first, each as `path:` followed by up to 40 one-line signatures (`def name(args)`, `class Name(Base)`, `NAME = …`), until the budget runs out (estimated at ≈3.5 characters per token). A file whose signatures no longer fit is listed by path alone while paths still fit.

The budget comes from `REPO_MAP_TOKENS` (default 1500). The map is built once per run from the fresh clone and is not refreshed after edits; a repo with no parseable Python gets an empty map. Because the ranking ignores what things are called, the map still puts the defining file `zq_core.py` above the test file in `eval/cases/pagination-obfuscated/`, a case where the buggy helper's names are meaningless (`zq1(aa, bb)`) and the issue names nothing (checked by `test_repo_map_surfaces_the_buggy_file_without_names` in `tests/test_retrieval_redesign.py`).

## 3. Exact-text search (`search_code`)

A Coder tool, defined in `default_tools` in `agent/loop.py`, that searches the workspace line by line with a Python regular expression. It needs no index, so it works whether or not semantic indexing succeeded, and it reads every file type. The Coder's system prompt points it at identifiers quoted in the issue or a stack trace, config constants, and non-Python files.

- **Arguments:** `pattern` (required; an invalid regex is a tool error) and an optional `path`, a file or directory confined like every tool path: inside the workspace and outside `.git` (default: the whole repo).
- **Skips** junk directories such as `.venv`, `venv`, `.git`, `node_modules`, `__pycache__`, tool caches, `dist` and `build`; symlinked files and anything else that resolves outside the workspace; anything but a regular file; files over 2 MB; and binary files (a NUL byte in the first 1,024 characters). Every file it reads passes the same opened-file check as `read_file` ([loop.md](loop.md), *The Tools*).
- **Returns** one `path:line: text` per match (repo-relative path, line stripped and cut to 200 characters) or `(no matches)`, and stops at `MAX_SEARCH_RESULTS` (100) with a note to narrow the pattern or path.

It is pure Python, so no `grep` or `rg` binary is needed.

## 4. Semantic retrieval (`agent/retrieval.py`)

```
walk_source_files ─▶ parse_file ─▶ embed_many (disk cache) ─▶ index_repo (in-memory ChromaDB)
                                                                     │
                     assemble_context (token-budgeted) ◀── retrieve ◀┘
```

### 4.1 File discovery (`walk_source_files`)

Yields every `.py` file plus every file whose extension has a loaded grammar (`agent.languages.supported_extensions()`), falling back to Python only if that module cannot be loaded. It skips the directories in `SKIP_NAMES` (virtualenvs, build output, VCS metadata, tool caches, `node_modules`, `.chroma`, `.embedding_cache`) and any directory containing `pyvenv.cfg`, which marks a virtualenv whatever its name. It also skips symlinked files, special files such as a FIFO, and anything that resolves outside the root (`_inside`): git stores symlinks, so a committed one can point at any file the worker can read, and opening a FIFO blocks until something writes to it. The older `walk_py_files` (Python only, same skip rules) serves only `build_call_graph`.

### 4.2 Chunking (`parse_file`)

`parse_file` dispatches by extension: `.py` goes to the dedicated Python parser (tree-sitter-python), other supported extensions go to `agent/languages.py`, and anything else yields no chunks. Both paths emit the same chunk dict (`kind`, `name`, `code`, `start_line`, `end_line`, `file`), where `kind` is `function`, `method`, `class`, `import` or `constants`.

**Python** (`_parse_python_file`):
- a `function` chunk per top-level function, decorators included: `_unwrap` reads through `decorated_definition` nodes, so a decorated function or method (`@app.route`, `@property`) is neither skipped nor misnamed;
- a `method` chunk per method, named `Class.method`;
- a `class` header chunk holding everything from the class line up to the first method (signature, docstring, class attributes), so a large class is not stored as one oversized blob; a class without methods is kept whole;
- an `import` chunk per top-level import statement, except `from __future__` imports;
- `constants` chunks: consecutive top-level assignments grouped into one chunk named after up to eight of their targets. Comments do not break a run; any other statement does. Without these, module-level constants were in no chunk and so invisible to search ([Why this order](#why-this-order)).

**Other languages** come from a declarative registry in `agent/languages.py`. Each `LanguageSpec` names the node types that are functions, classes, imports, constants and wrappers (such as JS/TS `export_statement`), and one generic walker turns them into the same chunks. Methods in class, impl or namespace bodies become `Class.method` chunks, nested types are walked recursively, and consecutive top-level constant declarations are grouped into `constants` chunks as in Python, except that a comment between two of them ends the group. Unlike Python, a `class` chunk keeps the whole class body (its methods are chunked separately as well), so large classes tend to trip the oversize warning below. Files with a NUL byte in their first 1 KB are skipped as binary.

| Language | Extensions | Grammar package |
|---|---|---|
| JavaScript | `.js` `.jsx` `.mjs` `.cjs` | `tree-sitter-javascript` |
| TypeScript, TSX | `.ts` `.mts` `.cts`, `.tsx` | `tree-sitter-typescript` |
| Go | `.go` | `tree-sitter-go` |
| Java | `.java` | `tree-sitter-java` |
| Rust | `.rs` | `tree-sitter-rust` |
| C | `.c` `.h` | `tree-sitter-c` |
| C++ | `.cpp` `.cc` `.cxx` `.hpp` `.hh` `.hxx` | `tree-sitter-cpp` |
| Ruby | `.rb` | `tree-sitter-ruby` |

Each grammar is a separately pinned wheel in `requirements.txt`, and every one is optional: a grammar that fails to import disables that language and nothing else. Python never goes through the registry, so it is unaffected either way. `tree-sitter-language-pack` 2.x is deliberately not used, because it downloads grammars on first use and a worker container may have no network egress. Adding a language takes one `LanguageSpec` entry in `_CANDIDATES` plus a pinned wheel. `python -m agent.languages` lists the grammars that loaded and runs a self-test.

### 4.3 Embedding and the cache (`embed_many`)

Chunks are embedded locally with sentence-transformers, using the model named by `EMBED_MODEL` (default `all-MiniLM-L6-v2`), loaded by `get_embedder()` on first use rather than at import. Which model to use, and how to switch, is covered in [Embedding model](#embedding-model).

- **Cache.** One JSON vector per chunk in `EMBEDDING_CACHE_DIR`, named by the SHA-1 of the embedder's identity plus the chunk text. The identity (`_embedder_id()`) is the model name, followed by `@<revision>` when `EMBED_MODEL_REVISION` is set and `+trust_remote_code` when `EMBED_TRUST_REMOTE_CODE` is on, since either can change the vectors a name produces. Unchanged chunks never reach the model again, across runs, and switching embedders can never serve another one's vectors. Cache misses are embedded in one batch per file; a corrupt entry is ignored with a warning and re-embedded. Nothing prunes the cache. Run directly, the cache lives in `agent/.embedding_cache` next to the code (a blank `EMBEDDING_CACHE_DIR` counts as unset). The worker image, whose `/app` its user cannot write, sets `/var/agent/embedding-cache` instead, owned by that user, and `docker-compose.yml` passes the same path as its default. That directory lasts as long as the container; to keep it across recreates, mount a volume at that path (a new named volume starts as a copy of the image's directory, owner included). Any other path must be writable by the worker's user (uid 1001).
- **Oversized chunks.** The embedder reads only the first part of a long chunk, so the rest is invisible to search (the `frobnicate_wobble` probe in [Why this order](#why-this-order)). At index time, a file with chunks whose estimated size exceeds `EMBED_TOKEN_LIMIT` (default 256, the default model's window) logs one warning that counts them and names the first five (`N chunk(s) exceed the embedder's 256-token window and will be only partially searchable: …`); every such chunk is stored with `truncated_embed: true` in its metadata. The size is the `count_tokens` estimate (≈3.5 characters per token), not the model's tokenizer. `EMBED_TOKEN_LIMIT` only sets this threshold and does not change what the model reads, so set it to the window of the model in `EMBED_MODEL`. Nothing reads `truncated_embed` at query time yet.

### 4.4 The index (`index_repo`, `index_file`, `drop_repo`)

Vectors live in one ChromaDB collection, `code`, held in memory (`chromadb.EphemeralClient()`) and opened on first use. Each chunk's metadata holds `file`, `kind`, `name`, `start_line`, `end_line`, `repo` and `truncated_embed`; file and repo paths are absolute, and the chunk ID is `<file>:<start_line>-<end_line>:<kind>`.

- **`index_repo(root)`** walks, parses, embeds and stores every file, after logging a file count per extension. Each file's old chunks are deleted before its new ones are written, so re-indexing never leaves stale duplicates when line numbers shift. A file that fails is logged and skipped. Returns the number of chunks indexed.
- **`index_file(fpath, root)`** re-indexes one file. The Coder's `edit_file` calls it after every successful edit or file creation, so retrieval tracks the working tree rather than the clone. It does nothing for a file whose language cannot be chunked, and a failure is logged without failing the edit.
- **`drop_repo(root)`** deletes every chunk indexed under a repo. The orchestrator calls it during cleanup; it is best-effort.

#### Why the vector store is in memory

Every run clones into its own workspace (`$WORKSPACE_ROOT/<run_id>/repo`), indexes it under that unique path and drops the index at cleanup, so nothing in an on-disk store would ever be read by a later run. Persisting it would add no reuse, only costs: a worker that died before cleanup would leave its vectors orphaned on disk for good, worker processes in one container (the compose worker runs with `--concurrency=2`) would contend for the same files, and a deployment would need a persistent volume for it. In memory, a dead process takes its index with it. The price is that every run re-indexes its repo, which the persisted embedding cache keeps cheap.

`drop_repo` is still needed because a Celery worker process is long-lived and serves many runs. Without it, the process-wide collection would keep a copy of every repo it had indexed: in-memory storage bounds that to one process lifetime, and `drop_repo` bounds it to one run. One consequence of the design: an index exists only in the process that built it, so the CLI needs `--auto-index` for `retrieve_context` to find anything.

### 4.5 Querying (`retrieve`, `assemble_context`)

`retrieve(query, repo=None, k=5, max_distance=None)`:
1. embeds the query and asks Chroma for the `2k` nearest chunks, filtered to `repo` when one is given (every run in a process shares the collection);
2. drops hits beyond the relevance floor: `max_distance`, or `RETRIEVAL_MAX_DISTANCE` when none is passed. Unset means no floor, and a value that is not a number is ignored with a warning;
3. moves test-file chunks behind implementation chunks, keeping the order within each group, and cuts to `k`. A chunk counts as a test when its file name starts with `test_` or ends with `_test.py`, or a directory in its path is named `test` or `tests`. Tests describe behaviour in plain language, so they embed well and used to crowd out the code that needs editing ([retrieval probes](evaluation.md#retrieval-probes)); a test still surfaces when little else matches.

It returns `[]` for an empty query, when there is no hit (the repo is not indexed, or nothing clears the floor), or on any error (logged). Callers cannot tell these cases apart and read an empty result as "nothing relevant found". Distances use the collection's default metric, squared L2, where smaller is closer. The floor is off by default because the right cutoff depends on the corpus: calibrate it with `eval/probe_retrieval_naming.py` before turning it on (`.env.example` carries a commented-out `1.7`), and again after changing `EMBED_MODEL`.

`assemble_context(query, repo=None, k=10, token_budget=4000)` packs the hits, in order, into one prompt-ready string. Each chunk is headed `# <path> (lines a-b)` with the path relative to `repo`, so the model sees the paths `edit_file` accepts rather than a throwaway workspace path. Packing stops at the first chunk that would overflow the budget, as measured by `count_tokens`. The callers:

- **the Planner** queries with the issue text, `k = PLANNER_RETRIEVAL_K` (10) and a budget of `PLANNER_TOKEN_BUDGET` (6000), and plans without the snippets if retrieval fails;
- **the Coder's `retrieve_context` tool** takes the model's query and `k` (default 8), with a budget of `RETRIEVE_TOKEN_BUDGET` (4000). An empty result comes back as `(no relevant code found — try another query, or index the repo first)`.

### 4.6 When indexing fails

The semantic layer is a helper, so its failures degrade a run rather than end it. In the orchestrator and the eval harness, an exception from `index_repo` is logged and the run goes on without the index. Inside `index_repo` a failing file is skipped, so if the embedding model cannot be loaded, or is refused (a model that ships its own code while `EMBED_TRUST_REMOTE_CODE` is off; see [How to switch](#how-to-switch)), every file with uncached chunks is skipped and the index holds none of them. A file whose chunks are all cached is still indexed, but every query must embed its own text, and fails. `retrieve` returns `[]` on error, which the Planner and `retrieve_context` treat as "nothing found". The eval harness reads the index back and loads the model itself, so a case with an empty index, or with a model that cannot load, is recorded with `retrieval: false` and `chunks_indexed: 0`, beside the embedder's identity (`embed_model`, `embedder_id`), and its Planner skips semantic search. Only the CLI's `--auto-index` treats an indexing exception as fatal.

---

## Embedding model

The default, `all-MiniLM-L6-v2`, is a small general-purpose text model (about 22M parameters) that reads at most 256 tokens of a chunk. That window is why `EMBED_TOKEN_LIMIT` defaults to 256, and why chunks above it are flagged at index time with the oversize warning and `truncated_embed: true` (section 4.3). One model is loaded per process, on first use, and it embeds both the chunks and the queries. `EMBED_MODEL` names it, and `EMBED_MODEL_REVISION` and `EMBED_TRUST_REMOTE_CODE` control how it loads ([How to switch](#how-to-switch)); together they make up the embedder's identity, which keys the embedding cache (section 4.3) and which the eval harness records with every case (`embedder_id`).

### The candidate: `jinaai/jina-embeddings-v2-base-code`

- **An 8192-token window**, 32 times the default's. Nearly every real function fits whole, so most of the chunks flagged today would be embedded in full rather than in part.
- **Trained on code**, in about 30 programming languages, which matters because `agent/languages.py` chunks JavaScript, TypeScript, Go, Java, Rust, C, C++ and Ruby as well as Python.
- **Fits the deployment:** about 161M parameters, 768 dimensions and an Apache-2.0 license. It is small enough for CPU, which is what the worker image provides (`docker/worker.Dockerfile` installs a CPU-only PyTorch build), and it needs no API key. Embedding stays local, so no source code leaves the machine for it: Hugging Face serves the weights and receives none of the code.

The alternatives, in short:

| Model | Size | Why not here |
|---|---|---|
| CodeRankEmbed | 137M | Similar size and window; a reasonable second candidate for [experiment E5](evaluation.md#experiments) |
| nomic-embed-code, SweRankEmbed-Large | 7B | Too large to run on every indexing pass in a worker container, although SweRankEmbed is trained for this very task, issue text to code |
| jina-code-embeddings 0.5b / 1.5b | 0.5–1.5B | Non-commercial license (CC BY-NC), and heavy for per-run indexing |
| voyage-code-3 | API | Costs money per index and sends every chunk of the repository to one more outside service |

### Caveats

- **Unmeasured here.** Leaderboards such as CoIR measure tasks like docstring-to-function search; this workload is issue text to the function that must change, inside one repository. The candidate is a hypothesis until experiment E5 in [evaluation.md](evaluation.md#experiments) measures it.
- **No embedder survives meaningless identifiers.** A better model raises the ceiling but keeps the failure mode the CLARC result describes ([Why this order](#why-this-order)), which is why similarity stays the last layer.
- **A bigger model costs time on every run.** Indexing sits on each run's critical path, between the clone and the Planner. The embedding cache spares only chunk texts the same model has already embedded, whichever repository they came from, so after a switch a repository's first run embeds nearly every chunk, and the compose worker's cache lasts only as long as its container. A 7B model would dominate a run's wall-clock time even where it fit in memory.

### How to switch

Setting `EMBED_MODEL` alone does not load this model. The loader settings exist and docker-compose passes them through (step 3), but steps 1 and 2 are not done: the first keeps the model from loading at all, and the second leaves the code it runs unpinned.

1. **Make the model's code importable.** The model's architecture is custom code on Hugging Face (its `config.json` maps `AutoModel` to Jina's own `JinaBertModel`, in `modeling_bert.py` of `jinaai/jina-bert-v2-qk-post-norm`). That code imports `find_pruneable_heads_and_indices` from `transformers.pytorch_utils`, a function transformers removed in 5.0, so with any 5.x release the import fails and the model does not load. `requirements.txt` pins `sentence-transformers==5.6.0`, which accepts transformers `>=4.41.0,<6.0.0`, but not transformers itself, so a fresh `pip install -r requirements.txt`, which the worker image also runs (`docker/worker.Dockerfile`), installs the newest 5.x release. Loading needs `transformers<5` pinned in `requirements.txt`, or a patched copy of that code.
2. **Pin that code.** It runs inside the worker, with the worker's credentials in reach, so read it first and pin it. `EMBED_MODEL_REVISION` (a commit sha, passed to sentence-transformers as `revision`) pins only the model's own repository; the code lives in `jinaai/jina-bert-v2-qk-post-norm`, which transformers fetches from its default branch. Its own pin, transformers' `code_revision`, has no setting here, and with sentence-transformers 5.6.0 a `code_revision` passed in `model_kwargs` does not reach transformers' `AutoModel` either.
3. **Set the variables where the worker reads them:** `EMBED_MODEL=jinaai/jina-embeddings-v2-base-code`, `EMBED_TOKEN_LIMIT=8192`, `EMBED_TRUST_REMOTE_CODE=true` and `EMBED_MODEL_REVISION=<commit sha>`, all read once, when `agent/retrieval.py` is imported ([Configuration](#configuration)). `get_embedder()` passes `trust_remote_code=True` only while `EMBED_TRUST_REMOTE_CODE` is on, and logs a warning when it does. With it off, a model whose config names code of its own (`auto_map`) is refused (`_refusal`): transformers would otherwise build its own BERT for the config's `bert` model type and initialise the weights the checkpoint lacks at random, and those meaningless vectors would be cached under the model's name. The refusal fails indexing loudly instead ([When indexing fails](#46-when-indexing-fails)). `EMBED_TOKEN_LIMIT` only moves the oversize threshold and does not change what the model reads, so it must equal the window the model really loaded with. `docker compose exec worker python -c "from agent import retrieval; print(retrieval.get_embedder().max_seq_length)"` prints that window, or fails with the reason the model cannot load; outside Docker, put the variables on the command line, because `agent/retrieval.py` does not load `.env` itself.
4. **Make the weights reachable.** The worker image pre-downloads only the default model, into its Hugging Face cache (`HF_HOME=/opt/hf-cache`, owned by `appuser`). Any other model, with its custom code, is downloaded into that cache on first use, which needs network access from the worker; a worker without it needs the files placed there beforehand.
5. **Measure.** Run the step-3 command first to confirm the model loads. Then run experiment E5 in [evaluation.md](evaluation.md#experiments) against the MiniLM baseline on the same cases, and keep the new model only if it passes that experiment's decision gate. Check each result row's `config` before reading it: a case whose index came out empty, or whose model would not load, shows `retrieval: false` and `chunks_indexed: 0` beside the `embedder_id` it tried, and measured no semantic index at all. Clearing the oversize warnings proves nothing on its own: they follow from `EMBED_TOKEN_LIMIT`, not from the model, and at 8192 a chunk is flagged only above about 28,700 characters. If `RETRIEVAL_MAX_DISTANCE` is set, calibrate it again for the new model (section 4.5).

Switching back is always safe: the embedding cache is keyed by the embedder's identity (the model name, plus the revision and the remote-code flag when they are set) as well as the chunk text, so neither model is ever served the other's vectors.

---

## Configuration

| Variable | Default | Read in | Effect |
|---|---|---|---|
| `REPO_MAP_TOKENS` | `1500` | `workers/tasks.py` | Token budget of the repo map |
| `EMBED_MODEL` | `all-MiniLM-L6-v2` | `agent/retrieval.py` | sentence-transformers model for chunks and queries |
| `EMBED_TOKEN_LIMIT` | `256` | `agent/retrieval.py` | Threshold for the oversize warning and `truncated_embed` |
| `EMBED_TRUST_REMOTE_CODE` | `false` | `agent/retrieval.py` | `1`, `true`, `yes` or `on` lets a model that ships its own code run it inside the worker; with it off such a model is refused ([How to switch](#how-to-switch)) |
| `EMBED_MODEL_REVISION` | unset | `agent/retrieval.py` | Commit sha that pins the model's own repository (`revision`) |
| `EMBEDDING_CACHE_DIR` | `agent/.embedding_cache`; `/var/agent/embedding-cache` in the worker image and under docker-compose | `agent/retrieval.py` | Directory of cached vectors. Blank means `agent/.embedding_cache`; docker-compose passes its own default in place of a blank value. With `docker run --env-file`, leave the variable out: a blank value there replaces the image's path and points the cache into `/app`, which the worker cannot write |
| `RETRIEVAL_MAX_DISTANCE` | unset (no floor) | `agent/retrieval.py` | Relevance floor for `retrieve` |
| `PLANNER_RETRIEVAL_K` | `10` | `agent/planner.py` | Chunks retrieved for the Planner |
| `PLANNER_TOKEN_BUDGET` | `6000` | `agent/planner.py` | Token budget of the Planner's snippets |

All of them are read from the process environment, which is set when the worker starts, so a change needs a worker restart. That holds for `REPO_MAP_TOKENS` and `RETRIEVAL_MAX_DISTANCE` too, although the code reads them per run and per query rather than once at import. Under docker-compose, `.env` only fills in `docker-compose.yml`, whose `x-agent-env` block passes every one of these to the worker, with the defaults above when a value is blank or missing; set them in `.env` and recreate the worker ([deployment.md](deployment.md) §4.1). `RETRIEVE_TOKEN_BUDGET` and `MAX_SEARCH_RESULTS` are constants in `agent/loop.py`.

To see the layers on a real repository:

```bash
python -m agent.repomap <repo> "<issue text>"   # the ranked map
python -m agent.retrieval <repo>                # index, sample queries, call graph, packed context
```

The first embedding call downloads the model unless it is already in the process's Hugging Face cache, which by default sits in the running user's home directory (`HF_HOME` moves it). The worker image sets `HF_HOME=/opt/hf-cache`, owned by `appuser`, and downloads the default model there during the build, so a fresh worker container starts with it; only another `EMBED_MODEL`, or a build whose download failed, makes the worker download on first use, which needs network access. [When indexing fails](#46-when-indexing-fails) covers what happens when the model cannot be loaded.

---

## Other helpers in `agent/retrieval.py`

- **`build_call_graph(root)`** builds a static `{file::function: {called names}}` map with `ast` over `.py` files. Nothing in the pipeline calls it; only the module's smoke test prints it. It could expand retrieval hits by one caller/callee hop, so that the agent also sees the code a change might break, but that is not built.
- **`count_tokens(text)`** is the token estimate used for packing and for the oversize check, deliberately independent of any one provider's tokenizer.
- **`embed_chunk(code)`** embeds a single chunk through `embed_many`.

## Known limits

- **The map and the locations are Python-only.** `repomap.py` uses `ast`, and `localize.py` matches Python tracebacks and definitions, so a non-Python repo gets chunking and `search_code` but no structural map and no KNOWN LOCATIONS. Porting the map onto the `agent/languages.py` registry is listed under [What's next](../README.md#whats-next) in the README.
- **Test de-prioritization follows Python naming.** Files such as `foo_test.go` or `foo.test.js` rank as implementation unless they sit under a `test/` or `tests/` directory.
- **Oversized chunks are flagged, not fixed.** Their tail stays unsearchable until a long-context model is adopted ([Embedding model](#embedding-model)) or chunks are split.
- **Some code is in no chunk.** In Python: top-level statements other than definitions, imports and assignments, such as the module docstring, bare calls like `setup(...)` and loops; `from __future__` imports; anything nested in a top-level `if`, `try` or `with` block (including `if __name__ == "__main__":`); and class-body statements after the first method. In the other languages, a top-level node that its `LanguageSpec` does not map to an import, function, class or constant is skipped with everything inside it: for example `module.exports = …`, `export { … }` and bare calls in JavaScript, `require` calls in Ruby, and the entire contents of a C or C++ header wrapped in an `#ifndef` include guard. `search_code` still finds all of it.
- **Chunk IDs can collide.** Two chunks of the same kind on the same lines (`import os; import sys`, or minified JavaScript) get the same ID; Chroma rejects the batch and that file is not indexed (the error is logged).
- **The indexers open files by path.** The walks above check each path, but the chunkers, the repo map and `index_file` (run after each edit) then open it by path, where the Coder's file tools and the identifier grep check the file they actually opened. With the sandbox off, a process that escaped a test run's process group could swap a file in between and get another file the worker can read into the index or the map; running as the worker's user, it could read that file itself anyway. It is one of the trusted-mode limits in [sandbox.md](sandbox.md#security-model).
- **The Coder's tool guidance predates the trust order.** Its system prompt and the `retrieve_context` tool description still say to start with semantic search; the trust order is applied to the Planner's context.
