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
| `cda/score.py` | Scores saved runs against the sandbox's answer key: precision, recall and accuracy (D-30, D-32) → `data/scores/` |
| `evals/cases/` | Eval cases (11, listed in D-33): `case.json` (with its `split`, dev or test, D-34) plus `core/` and `fix/` patches per repo |
| `cda/evals.py` | Batch runs of A and/or B over a split, labelled with a `variant`, and a report comparing variants (D-34) |
| `evals/RESULTS.md` | Tracked eval results, one section per variant, written by `cda.evals report --save` |
| `cda/guards.py` | Answer checks: paths and package bumps for A and B (D-35); missed impact and unsupported breakpoints for B only (D-36). Each sends the plan back once |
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
.venv/bin/python -m cda.evals run --set dev --approach agent --runs 3 --variant <label>   # the user starts these
.venv/bin/python -m cda.evals report --set dev   # compare variants
.venv/bin/python -m cda.evals report --set dev --save --variant <label> --note "<what changed>"   # write evals/RESULTS.md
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
- Tune B on the `dev` cases only. Run the `test` cases once, at the end, for the reported numbers (D-34).
- A sandbox case's `full` phase must pass every test before the case is used. Write patches with `git diff` from
  the repo root, against a fresh clone of the bundle. Version bumps come from `releases` in `case.json`, not from the patches.
- Writing a case (D-33):
  - `core` is the change the request asks for (for a contract change, only the contract edit in the publishing repo);
    `fix` is everything else the full change needs: consumers, tests, migrations, regenerated files.
  - Do not rename files in a patch: the sandbox lists only a renamed file's new path, which no plan can name.
    Rename the type and keep the file.
  - Generated files go in `fix`: the OpenAPI documents that building Catalog.API rewrites, EF migrations and the model
    snapshot. `dotnet-ef` names the class `_<timestamp>_<Name>`: rename it to `<Name>`, and keep the namespace the
    other migrations in that project use. Catalog.API has no EF Design package: add it only while generating, never in the patch.
  - Check a case without the sandbox: apply core, then fix, to fresh clones; release; build Catalog.API, Ordering.API and
    both functional test projects; run the contract tests and Ordering's unit tests. Functional tests are only compiled;
    the sandbox's `full` phase proves them. Write the breakpoints you expect in `notes` and say the sandbox decides.
  - A trap case (`"kind": "trap"`) may have no patches: its correct answer is no change.
- Never point the host tier at model-written patches; it runs outside the container (D-29).
- Every LLM run is saved as a `RunRecord`-shaped JSON in `data/runs/`, recording latency, tokens,
  requests, tool calls, `unknown_files` and any error. The evals depend on it.
- Use `temperature=0` for anything that gets evaluated.
- Paths in plans are repo-relative. Use `known_file()` and `check_paths()` to flag invented paths.
- Python 3.12 with type hints. Pin new dependencies in `requirements.txt`. Keep `requirements.lock.txt`
  in sync.
- C# in `ingestion/` must build with zero warnings. If you change the id scheme or the JSON shape,
  update `cda/graph.py` and its tests in the same change.

## Status (2026-12-09)

Done:

- the split
- bundles and bootstrap
- Roslyn ingestion, the graph and the vector index
- the inspector UI: Runs (A or B, saved runs, B's tool calls), Sandbox and Scorer tabs (D-31)
- Approach A
- The sandbox (D-29)
- The scorer (D-30): precision and recall per run and per approach, plus accuracy (D-32); a "Score latest run" button
- Approach B on gpt-4.1 with a 12-call budget (D-27) and data-flow graph notes (D-28): runs take 20-32 s
- The eval set: 11 cases (D-33). Six have sandbox answer keys (`rename-orderid`, `buyer-contact`,
  `rename-picturefilename`, `rename-paid-event`, `filter-orders-by-status`, `restock-on-cancel`); five are written and
  checked locally but not yet run in the sandbox (`cache-catalog-prices`, `reorder-past-order`, `digital-only-orders`,
  `unknown-product-rejected`, `validate-create-item`)
- First B results on the new cases (gpt-4.1, one run each): `rename-paid-event` 55% accuracy (2 of 3 breakpoints),
  `filter-orders-by-status` 40% (all files, but missed the unit test that stops compiling), `restock-on-cancel` 0%
  (planned the restock without noticing that a paid order cannot be cancelled; see O-3)

Next:

1. The user runs the five remaining cases in the sandbox, then A and B on every case.
2. Split the cases into dev and test before tuning B, so the reported numbers are not tuned to the cases.
3. Improve B (O-3), measured on the eval set.
4. Update the design doc.
