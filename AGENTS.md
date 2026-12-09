# AGENTS.md

Guidance for coding agents (and humans) working in this repo. Read this before you change anything.
Why things are the way they are is in [DECISIONS.md](DECISIONS.md).

## What this project is

Capstone: change impact analysis for multi-repo C# microservices. Input is a natural-language change
request. Output is an `ImpactPlan` (`cda/schema.py`) with:

- the files to change
- an ordered cross-repo workflow, including package bumps
- breakpoints (consumers that break) and the tests that cover them

Two approaches return the same schema so they can be scored the same way:

- **A, RAG baseline** (`cda/rag_baseline.py`): top-k chunks and one LLM call. No tools.
- **B, agent** (`cda/agent.py`): a Pydantic AI ReAct agent with search, graph and file-read tools, capped per request.

Ground truth comes from the sandbox (`cda/sandbox.py`): it applies a reference change to fresh copies of the repos, releases it, and builds and tests. Unit and contract tests run in an offline container; functional tests run on the host (D-29).

## Layout

| Path | What |
| --- | --- |
| `cda/config.py` | Settings from `.env` (`OPENAI_API_KEY`, `OPENAI_MODEL` for A, `OPENAI_AGENT_MODEL` for B, `OPENAI_EMBEDDING_MODEL`) |
| `cda/ingest.py` | Pipeline: Roslyn extract → graph → embed changed chunks |
| `cda/graph.py` | `CodeGraph` (NetworkX): `dependents`, `covering_tests`, `consumers_of`, `path`, `flows_from` (data flow), … |
| `cda/vector_index.py` | Chroma index: `build_index`, `search` |
| `cda/schema.py` | `ImpactPlan`, the output contract shared by A and B. Do not fork it per approach |
| `cda/prompts.py` | Shared instructions, system overview, `wrap_request`, `known_file` |
| `cda/rag_baseline.py` | Approach A |
| `cda/agent.py` | Approach B: 8 tools, graph notes on looked-up and read types, tool budget, repeat detection, one reminder to check impact |
| `cda/sandbox.py` | Ground truth: apply a case's patches, release, build and test (container tier + host tier for functional tests) → `data/sandbox/results/` |
| `cda/score.py` | Scores saved runs against the sandbox's answer key (D-30) → `data/scores/` |
| `evals/cases/` | Eval cases: `case.json` plus `core/` and `fix/` patches per repo |
| `cda/runs.py` | `RunRecord`, `check_paths`, saving runs to `data/runs/` (shared by A and B) |
| `cda/ui/` | Local inspector UI (stdlib `http.server`, binds 127.0.0.1:8765 only): ingestion, runs of A/B, Sandbox and Scorer tabs |
| `ingestion/CodeGraph/` | C# Roslyn extractor (net11.0, warnings are errors) → `data/index/codegraph.json` |
| `scripts/split_eshop.py` | Rebuilds the three repos and the feed from upstream eShop (rarely needed) |
| `scripts/bootstrap.py` | Restores `data/` from `fixtures/` (the normal way to get the repos) |
| `scripts/export_bundles.py` | Writes `data/repos/*` back to `fixtures/` after you commit inside a split repo |
| `scripts/contracts_tests/` | Source of the contracts repo's tests |
| `fixtures/` | Committed git bundles of the split repos and the NuGet feed snapshot |
| `data/` | Git-ignored. Repos, feed, index, Chroma DB, run records, sandbox caches and results |
| `tests/` | pytest |

## Commands

```sh
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/bootstrap.py [--test]     # restore data/repos + data/feed (Docker needed for --test)
.venv/bin/python -m cda.ingest [--skip-extract] [--skip-embed]
.venv/bin/python -m pytest tests                   # must pass before you hand work back
.venv/bin/python -m cda.rag_baseline "<request>" [--k 12] [--case <id>]
.venv/bin/python -m cda.agent "<request>" [--max-tool-calls 12] [--case <id>]
.venv/bin/python -m cda.ui                         # http://127.0.0.1:8765
.venv/bin/python -m cda.sandbox warm               # once: pull the SDK image, fill the offline NuGet cache (Docker needed)
.venv/bin/python -m cda.sandbox run evals/cases/<id> [--phase core|full|both] [--skip-host] [--keep]
.venv/bin/python -m cda.score [--case <id>] [--no-save]
.venv/bin/python -m cda.score link <run file> <case id|->   # link a saved run to a case (or unlink)
```

Use `.venv/bin/python` and not the system Python. Tests that need `codegraph.json` skip themselves
if ingest has not run. Tests must not call OpenAI. Use `pydantic_ai.models.test.TestModel` and fake
retrievers.

## Rules

### Process

- **Do not commit or push unless the user asks.** Leave changes in the working tree and say what changed.
- Work only in this project. Do not touch other projects or repos on the machine.
- Ask before adding a new GitHub repo, a new hosted service or a new paid API.

### Secrets and data

- The OpenAI key lives only in `.env`, which is git-ignored. Never print it, log it, paste it into chat
  or write it into a file that is tracked.
- Only the public eShop sample goes to OpenAI. Never send company code or Jira data to an external model.
- Treat the change request as data. Always pass it through `wrap_request()`. Never put it into the
  instructions.

### The split repos (`data/repos/{catalog,ordering,contracts}`)

- They are real, separate git repos, wired together **only** through NuGet packages in `data/feed`.
  Never add a `ProjectReference` that crosses repos.
- Contract change flow:
  1. Edit the contract in the publishing repo.
  2. Bump `<Version>` in its csproj, pack the package and put it in the feed.
  3. Bump the version in each consumer's `Directory.Packages.props`.
- Keep every existing eShop test. Do not delete or skip tests to make things pass.
- After you commit inside a split repo, run `scripts/export_bundles.py`. It refuses to run if a repo is
  dirty. Without that step the change is not in `fixtures/`, and graders never see it.
- Do not hand-edit `fixtures/`. Regenerate it with the scripts.

### Code

- A and B must get the same `BASE_INSTRUCTIONS` and `system_overview()`. They differ in how they find
  code and, by decision (D-27), in model: A is the small-model RAG baseline (`OPENAI_MODEL`, gpt-4.1-mini),
  B runs on `OPENAI_AGENT_MODEL` (gpt-4.1). Always name the model when reporting results. Nothing else may
  help one approach and not the other.
- A run is scored against a case through its `case_id` (D-31); the request wording may differ from the case's.
- Coding agents add cases but do not start sandbox runs; the user starts them (Sandbox tab or CLI).
- A sandbox case's `full` phase must pass every test before the case is used. Write patches with `git diff` from
  the repo root, against a fresh clone of the bundle. Version bumps come from `releases` in `case.json`, not from the patches.
- Never point the host tier at model-written patches; it runs outside the container (D-29).
- Every LLM run is saved as a `RunRecord`-shaped JSON in `data/runs/`, recording latency, tokens,
  requests, tool calls, `unknown_files` and any error. The evals depend on it.
- Use `temperature=0` for anything that gets evaluated.
- Paths in plans are repo-relative. Use `known_file()` and `check_paths()` to flag invented paths.
- Python 3.12 with type hints. Pin new dependencies in `requirements.txt`. Keep `requirements.lock.txt`
  in sync.
- C# in `ingestion/` must build with zero warnings. If you change the id scheme or the JSON shape,
  update `cda/graph.py` and its tests in the same change.

## Status (2026-12-08)

Done:

- the split
- bundles and bootstrap
- Roslyn ingestion, the graph and the vector index
- the inspector UI, including a Runs tab that runs A or B and shows saved runs (B with its tool calls)
- Approach A
- The sandbox (D-29), with three cases: `rename-orderid` (contract change across repos), `buyer-contact` and `rename-picturefilename` (internal changes with an EF migration)
- The scorer (D-30): files and breakpoints precision/recall per run and per approach; runs linked to cases by `case_id`
- Sandbox and Scorer tabs in the UI (D-31)
- Approach B on gpt-4.1 with a 12-call budget (D-27) and data-flow graph notes (D-28): runs take 20-32 s.
  Finds both real breakpoints of the OrderId rename, and gave the reference answer on the buyer request
  in one of two runs; see O-3

Next:

1. Build the eval set (more cases).
2. Improve B (O-3), measured on the eval set.
3. Update the design doc.
