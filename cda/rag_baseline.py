"""Approach A, the baseline: vanilla RAG.

    change request --embed--> top-k similar code chunks (Chroma) --> one LLM call --> ImpactPlan

No tools, no graph, no second look: whatever the k chunks show is all the model knows. Every run is
saved to data/runs/ with the retrieved chunks, token usage and latency, for the evals.

Usage:  .venv/bin/python -m cda.rag_baseline "Rename OrderId to OrderNumber on OrderStockConfirmedIntegrationEvent"
"""
from __future__ import annotations

import argparse
import json
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

from pydantic_ai import Agent
from pydantic_ai.models import Model

from cda.config import ROOT, get_settings
from cda.ingest import CODEGRAPH_JSON
from cda.prompts import BASE_INSTRUCTIONS, known_file, system_overview, wrap_request
from cda.schema import ImpactPlan
from cda.vector_index import SearchHit, search

RUNS_DIR = ROOT / "data" / "runs"
DEFAULT_K = 12

RAG_INSTRUCTIONS = """\
You have no tools. Below the change request you are given the code chunks most similar to it, retrieved
from a vector index over all three repos (most similar first). Each chunk starts with a header naming its
repo, project, file and line range. Base your answer only on these chunks and the system overview.
"""


@dataclass
class RunRecord:
    approach: str
    request: str
    model: str
    k: int
    started_at: str
    latency_s: float
    input_tokens: int
    output_tokens: int
    requests: int
    tool_calls: int
    retrieved: list[dict]
    plan: dict | None
    unknown_files: list[str] = field(default_factory=list)  # paths in the plan that do not exist in data/repos
    error: str | None = None
    saved_to: str | None = None


def format_context(hits: list[SearchHit]) -> str:
    blocks = []
    for i, h in enumerate(hits, 1):
        blocks.append(f"### Chunk {i} (similarity {h.score})\n```csharp\n{h.text}\n```")
    return "\n\n".join(blocks)


def build_prompt(request: str, hits: list[SearchHit]) -> str:
    return f"{wrap_request(request)}\n\nRetrieved code ({len(hits)} chunks, most similar first):\n\n{format_context(hits)}"


def check_paths(plan: ImpactPlan) -> list[str]:
    paths = {(f.repo, f.file) for f in plan.files_to_change}
    paths |= {(s.repo, f) for s in plan.workflow for f in s.files}
    paths |= {(b.repo, b.file) for b in plan.breakpoints}
    return sorted(f"{repo}/{file}" for repo, file in paths if not known_file(repo, file))


def run(request: str, k: int = DEFAULT_K, model: Model | str | None = None,
        retriever: Callable[[str, int], list[SearchHit]] | None = None, save: bool = True) -> RunRecord:
    settings = get_settings()
    model = model or f"openai:{settings.model}"
    retriever = retriever or (lambda q, n: search(q, k=n, settings=settings))
    doc = json.loads(CODEGRAPH_JSON.read_text())

    agent = Agent(model, output_type=ImpactPlan,
                  instructions=BASE_INSTRUCTIONS + "\n" + system_overview(doc) + "\n" + RAG_INSTRUCTIONS,
                  model_settings={"temperature": 0})

    started = datetime.now(timezone.utc)
    t0 = time.perf_counter()
    hits = retriever(request, k)
    record = RunRecord(
        approach="rag", request=request, model=model if isinstance(model, str) else model.model_name, k=k,
        started_at=started.isoformat(timespec="seconds"), latency_s=0.0, input_tokens=0, output_tokens=0,
        requests=0, tool_calls=0,
        retrieved=[{"id": h.chunk_id, "repo": h.repo, "file": h.file, "lines": [h.start_line, h.end_line],
                    "kind": h.kind, "score": h.score} for h in hits],
        plan=None)
    try:
        result = agent.run_sync(build_prompt(request, hits))
        record.plan = result.output.model_dump()
        record.unknown_files = check_paths(result.output)
        usage = result.usage
        record.input_tokens, record.output_tokens, record.requests = usage.input_tokens, usage.output_tokens, usage.requests
    except Exception as e:  # noqa: BLE001 - recorded for failure analysis
        record.error = f"{type(e).__name__}: {e}"
    record.latency_s = round(time.perf_counter() - t0, 2)

    if save:
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        slug = re.sub(r"[^a-z0-9]+", "-", request.lower())[:40].strip("-")
        path = RUNS_DIR / f"{started.strftime('%Y%m%dT%H%M%S')}-rag-{slug}.json"
        record.saved_to = str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)
        path.write_text(json.dumps(asdict(record), indent=2))
    return record


def print_record(r: RunRecord) -> None:
    print(f"\nRAG baseline · {r.model} · k={r.k} · {r.latency_s}s · {r.input_tokens} in / {r.output_tokens} out tokens")
    print("retrieved:", ", ".join(f"{h['repo']}/{h['file'].split('/')[-1]} ({h['score']})" for h in r.retrieved))
    if r.error:
        print("ERROR:", r.error)
        return
    p = ImpactPlan.model_validate(r.plan)
    print("\nSummary:", p.summary)
    print("\nFiles to change:")
    for f in p.files_to_change:
        print(f"  {f.repo}/{f.file}: {f.change}")
    print("\nWorkflow:")
    for s in sorted(p.workflow, key=lambda s: s.order):
        bumps = "; ".join(f"{b.package} {b.from_version}->{b.to_version}" for b in s.package_bumps)
        print(f"  {s.order}. [{s.repo}] {s.action}" + (f"  ({bumps})" if bumps else ""))
    print("\nBreakpoints:")
    for b in p.breakpoints:
        print(f"  [{b.kind}] {b.repo}/{b.file} {b.symbol}: {b.reason}")
        if b.covering_tests:
            print(f"      tests: {', '.join(b.covering_tests)}")
    if p.assumptions:
        print("\nAssumptions:", *[f"  - {a}" for a in p.assumptions], sep="\n")
    if r.unknown_files:
        print("\nPaths that do not exist in the repos:", ", ".join(r.unknown_files))
    if r.saved_to:
        print(f"\nsaved: {r.saved_to}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("request", help="the change request, in plain language")
    parser.add_argument("--k", type=int, default=DEFAULT_K, help="number of chunks to retrieve")
    args = parser.parse_args()
    print_record(run(args.request, k=args.k))


if __name__ == "__main__":
    main()
