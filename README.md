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
