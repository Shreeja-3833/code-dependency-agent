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
