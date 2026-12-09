# code-dependency-agent

Capstone: change impact analysis for multi-repo C# microservices. Given a natural-language
change request, predict which repos and files must change, in what order, and which consumers
will break; then validate the prediction in a Docker sandbox.

Rules for working in the repo are in [AGENTS.md](AGENTS.md); why things are the way they are is in
[DECISIONS.md](DECISIONS.md).

## Layout

| Path | What |
| --- | --- |
| `ingestion/` | C# Roslyn tool: extracts symbols, cross-repo references, test coverage |
| `cda/` | Python: graph + vector index, RAG baseline (A), agent (B), answer checks, run records, sandbox, scorer, batch evals, inspector UI |
| `evals/` | Eval cases (`cases/`) and tracked results (`RESULTS.md`) |
| `data/` | eShop split into 3 repos + generated indexes (git-ignored) |
| `tests/` | pytest |

## Setup

```sh
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env   # then add OPENAI_API_KEY (model names have defaults)
.venv/bin/python -m cda.smoke
```

`.env` sets `OPENAI_MODEL` (Approach A, default `gpt-4.1-mini`), `OPENAI_AGENT_MODEL` (Approach B,
default `gpt-4.1`) and `OPENAI_EMBEDDING_MODEL`. Also needed: .NET SDK (for Roslyn ingestion and building eShop) and Docker (sandbox).

## The eShop repos

`data/repos/` holds three separate git repos split from [dotnet/eShop](https://github.com/dotnet/eShop),
wired together only through NuGet packages in a local feed (`data/feed/`, standing in for a company NuGet server):

| Repo | Publishes | Consumes |
| --- | --- | --- |
| `catalog` | `eShop.Catalog.Contracts` | `eShop.Ordering.Contracts` |
| `ordering` | `eShop.Ordering.Contracts` | `eShop.Catalog.Contracts` |
| `contracts` | — | both; tests them together |

They travel inside this repo as git bundles (`fixtures/repos/*.bundle`, one file per repo with full history)
plus a snapshot of the feed (`fixtures/feed/`). To recreate them (Docker must be running for `--test`):

```sh
.venv/bin/python scripts/bootstrap.py --test
```

After committing changes inside a split repo, run `scripts/export_bundles.py` and commit `fixtures/`.
`scripts/split_eshop.py` rebuilds everything from upstream eShop from scratch (only needed to redo the split).

## Ingestion

```sh
.venv/bin/python -m cda.ingest            # extract with Roslyn, build the graph, embed changed chunks
.venv/bin/python -m cda.vector_index "orders should record a cancellation reason"
.venv/bin/python -m pytest tests
```

- `ingestion/CodeGraph` (C#, Roslyn) loads every repo's solution and writes `data/index/codegraph.json`:
  projects and the eShop packages they publish/consume, symbols, reference edges (calls, accesses, creates,
  uses_type, inherits, implements, overrides, subscribes, and `flows_to`: which fields are passed into which
  calls and constructors), HTTP endpoints, the URLs tests call, and
  class/method code chunks. Symbol ids are `<assembly>|<doc comment id>`, identical for source and
  NuGet-package symbols, so edges cross repos.
- `cda/graph.py` loads it into NetworkX: `dependents()` (what breaks), `covering_tests()`, `consumers_of()`,
  `flows_from()` (data flow; not walked for breakpoints).
- `cda/vector_index.py` embeds chunks into Chroma (`data/index/chroma`) and searches them.

## Inspecting ingestion

```sh
.venv/bin/python -m cda.ui     # http://127.0.0.1:8765 (localhost only)
```

Tabs: Overview (counts, projects, packages), Chunks (raw code, embedded text, stored vector, nearest
neighbours), Vector space (PCA map of all embeddings), Search (Approach A's retrieval), Impact (graph
dependents, covering tests, package consumers), Runs (A / B): start a run of either approach (optionally for an
eval case) and browse saved runs, with B's tool calls in order, Sandbox: the eval cases, their patches and results,
and a button that runs the sandbox, Scorer: A and B side by side against a case's answer key, Run ingest.

## Approach A: RAG baseline

```sh
.venv/bin/python -m cda.rag_baseline "Rename OrderId to OrderNumber on OrderStockConfirmedIntegrationEvent"
```

Embeds the request, retrieves the top 12 chunks, and makes one LLM call that returns an `ImpactPlan`
(`cda/schema.py`, shared with the agent): files to change, ordered workflow with package bumps,
breakpoints with covering tests, assumptions. Runs are saved to `data/runs/`.

## Approach B: agent

```sh
.venv/bin/python -m cda.agent "Rename OrderId to OrderNumber on OrderStockConfirmedIntegrationEvent" [--max-tool-calls 12]
```

A Pydantic AI agent on `OPENAI_AGENT_MODEL` (gpt-4.1) that returns the same `ImpactPlan`. It has 8 tools:
`search_code`, `find_symbol`, `uses`, `dependents`, `covering_tests`, `package_info`, `read_file` and
`list_files`. Each type it looks up or reads comes with graph notes: package or internal, who creates it,
which fields are passed into what, how it is stored (EF Core, migrations) and which tests reach it.
After 12 tool calls the tools tell it to answer; repeated calls are refused, and it is reminded once if it
answers without checking dependents or covering tests. A and B share the same base instructions and system
overview (`cda/prompts.py`). Runs are saved to `data/runs/` with the full tool log (`cda/runs.py`).

A runs on the smaller model on purpose, as the baseline (DECISIONS.md, D-27). Runs of B take about 20 to 32 s.

## Answer checks

Before a plan is accepted, `cda/guards.py` checks it and sends it back once, with the reasons, if it fails:

- **A and B** (D-35): every file must exist unless the plan marks it `new_file`, and package bumps must match the
  contract files that change (a bump with no contract change, or a contract change with no bump).
- **B only** (D-36), from the dependency graph: files that construct, call or read what the plan changes but are not
  in it (B decides whether each needs a change or breaks), and breakpoints no dependency connects to the change.

The checks never edit a plan; one that still fails is scored as it is. Messages sent back are saved as `checks_sent`.

## Sandbox: ground truth

```sh
.venv/bin/python -m cda.sandbox warm                          # once: SDK image + offline NuGet cache
.venv/bin/python -m cda.sandbox run evals/cases/rename-orderid
```

A case (`evals/cases/<id>/`) is a request plus patches: `core/` (the change) and `fix/` (the edits that make
everything pass again). The sandbox clones fresh copies of the repos from `fixtures/` and applies the patches. It then
bumps and packs the published package and bumps each consumer's pin. Phase `core` runs only the change: what fails to
compile and which tests fail is the ground truth for breakpoints. Phase `full` adds the fixes and must pass.

Unit and contract tests build and run in a container with no network, as a non-root user, under CPU, memory and time
limits. The functional tests start Postgres through Aspire, so they run on the host (DECISIONS.md, D-29). Results are
saved to `data/sandbox/results/`.

## Eval cases

`evals/cases/` holds 11 cases, chosen to differ in shape: contract changes across repos (`rename-orderid`,
`rename-paid-event`, `digital-only-orders`), changes inside one service with an EF migration (`buyer-contact`,
`rename-picturefilename`), a filter (`filter-orders-by-status`), a new API (`reorder-past-order`), catalog data cached
in Ordering (`cache-catalog-prices`), invalid and duplicate data (`unknown-product-rejected`, `validate-create-item`)
and a trap whose right answer is no change (`restock-on-cancel`). DECISIONS.md, D-33, lists them with their
breakpoints and the rules for writing a case. Each `case.json` has `notes` on what the reference change does and what
it breaks.

## Scoring

```sh
.venv/bin/python -m cda.score
```

Matches each saved run of A or B to its case (by the `case_id` set with `--case`, in the Runs tab, or with
`python -m cda.score link <run> <case>`; otherwise by exact request text), and compares the run with the sandbox's answer key:
`files_to_change` against the files the full reference change touched, and `breakpoints` against what failed in the
core phase. It prints precision, recall and accuracy per run and per approach, and saves the report to `data/scores/`
(DECISIONS.md, D-30).

Accuracy is correct ÷ (correct + extra + missed), for breakpoints and for code files; a run's accuracy is the mean of
the two (D-32). In the Scorer tab, pick a case and press **Score latest run** to score its newest run of A and of B.

## Evals

```sh
.venv/bin/python -m cda.evals run --set dev --approach both --runs 3 --variant <label>
.venv/bin/python -m cda.evals report --set dev --save --variant <label> --note "<what changed>"
```

The cases are split into 6 dev cases, used to improve B, and 5 test cases, run once at the end (D-34). Every run is
labelled with a `variant`; the report averages per case and then across cases, and `--save` writes the variant's
section to `evals/RESULTS.md`, the tracked record of every result.

| Set (3 runs per case) | B, `gpt-4.1` | A, `gpt-4.1-mini` |
| --- | --- | --- |
| dev, before the answer checks | 41% | 22% |
| dev, with the answer checks (D-35, D-36) | 49% | 27% |
| **test, final** | **44%** | **21%** |
