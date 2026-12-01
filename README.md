# code-dependency-agent

Capstone: change impact analysis for multi-repo C# microservices. Given a natural-language
change request, predict which repos and files must change, in what order, and which consumers
will break; then validate the prediction in a Docker sandbox.

## Layout

| Path | What |
| --- | --- |
| `ingestion/` | C# Roslyn tool: extracts symbols, cross-repo references, test coverage |
| `cda/` | Python: graph + vector index, RAG baseline (A), ReAct agent (B), guardrails, sandbox, evals |
| `data/` | eShop split into 3 repos + generated indexes (git-ignored) |
| `tests/` | pytest |

## Setup

```sh
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env   # then add OPENAI_API_KEY
.venv/bin/python -m cda.smoke
```

Also needed: .NET SDK (for Roslyn ingestion and building eShop) and Docker (sandbox).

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
  uses_type, inherits, implements, overrides, subscribes), HTTP endpoints, the URLs tests call, and
  class/method code chunks. Symbol ids are `<assembly>|<doc comment id>`, identical for source and
  NuGet-package symbols, so edges cross repos.
- `cda/graph.py` loads it into NetworkX: `dependents()` (what breaks), `covering_tests()`, `consumers_of()`.
- `cda/vector_index.py` embeds chunks into Chroma (`data/index/chroma`) and searches them.

## Inspecting ingestion

```sh
.venv/bin/python -m cda.ui     # http://127.0.0.1:8765 (localhost only)
```

Tabs: Overview (counts, projects, packages), Chunks (raw code, embedded text, stored vector, nearest
neighbours), Vector space (PCA map of all embeddings), Search (Approach A's retrieval), Impact (graph
dependents, covering tests, package consumers), Run ingest.

## Approach A: RAG baseline

```sh
.venv/bin/python -m cda.rag_baseline "Rename OrderId to OrderNumber on OrderStockConfirmedIntegrationEvent"
```

Embeds the request, retrieves the top 12 chunks, and makes one LLM call that returns an `ImpactPlan`
(`cda/schema.py`, shared with the agent): files to change, ordered workflow with package bumps,
breakpoints with covering tests, assumptions. Runs are saved to `data/runs/`.
