"""The run record both approaches save to data/runs/, so the evals can read A and B the same way."""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime

from cda.config import ROOT
from cda.prompts import known_file
from cda.schema import ImpactPlan

RUNS_DIR = ROOT / "data" / "runs"


@dataclass
class RunRecord:
    approach: str                     # "rag" (A) or "agent" (B)
    request: str
    model: str
    k: int | None                     # chunks retrieved per search (A: the one search; B: not fixed)
    started_at: str
    latency_s: float
    input_tokens: int
    output_tokens: int
    requests: int
    tool_calls: int
    retrieved: list[dict]             # code chunks the model saw through search
    plan: dict | None
    unknown_files: list[str] = field(default_factory=list)  # paths in the plan that do not exist in data/repos
    error: str | None = None
    saved_to: str | None = None
    tool_log: list[dict] = field(default_factory=list)      # B only: every tool call, its arguments and result


def check_paths(plan: ImpactPlan) -> list[str]:
    """Paths named in the plan that do not exist in data/repos: invented by the model."""
    paths = {(f.repo, f.file) for f in plan.files_to_change}
    paths |= {(s.repo, f) for s in plan.workflow for f in s.files}
    paths |= {(b.repo, b.file) for b in plan.breakpoints}
    return sorted(f"{repo}/{file}" for repo, file in paths if not known_file(repo, file))


def save(record: RunRecord, started: datetime) -> None:
    """Writes the record to data/runs/<UTC time>-<approach>-<request slug>.json and sets record.saved_to."""
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", record.request.lower())[:40].strip("-")
    path = RUNS_DIR / f"{started.strftime('%Y%m%dT%H%M%S')}-{record.approach}-{slug}.json"
    record.saved_to = str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)
    path.write_text(json.dumps(asdict(record), indent=2))
