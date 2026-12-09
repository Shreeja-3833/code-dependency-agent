"""Makeshift local UI for inspecting ingestion output: chunks, the vector index and graph queries.

Usage:  .venv/bin/python -m cda.ui            then open http://127.0.0.1:8765
Serves on localhost only. Reads data/index/codegraph.json, data/index/chroma and data/runs. The Search
tab and the "Run ingest" button call OpenAI (embeddings); "Run" on the Runs tab runs Approach A (one
embedding plus one chat call) or Approach B (the agent: several chat calls and tool calls). Everything else
is local. The Sandbox tab starts `python -m cda.sandbox run` for a case in the background (Docker, no OpenAI);
the Scorer tab reads saved runs and sandbox results and can link a run to a case.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np

from cda import agent, rag_baseline, runs, sandbox, score
from cda.config import ROOT, get_settings
from cda.graph import CodeGraph
from cda.ingest import CODEGRAPH_JSON
from cda.vector_index import _collection, embedding_text, search

HOST, PORT = "127.0.0.1", 8765
INDEX_HTML = Path(__file__).with_name("index.html")
RUN_NAME = runs.RUN_FILE  # a bare file name in data/runs, nothing that walks out of it
RESULT_NAME = re.compile(r"^\d{8}T\d{6}-[a-z0-9-]+-(core|full)\.json$")
SANDBOX_PHASES = ("both", "core", "full")
MAX_PATCH_CHARS = 400_000
MAX_JOB_LOG_LINES = 3000
MAX_REQUEST_CHARS = 4000
MAX_K = 30
MAX_TOOL_CALLS = 40
APPROACHES = ("rag", "agent")


class State:
    """Loaded lazily and reset after each ingest run."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        self._graph: CodeGraph | None = None
        self._projection: dict | None = None

    @property
    def graph(self) -> CodeGraph:
        if self._graph is None:
            if not CODEGRAPH_JSON.exists():
                raise FileNotFoundError("data/index/codegraph.json not found: run ingest first")
            self._graph = CodeGraph.load(CODEGRAPH_JSON)
        return self._graph

    @property
    def collection(self):
        return _collection(get_settings())


STATE = State()


def short(symbol_id: str) -> str:
    """'Catalog.API|M:eShop.Catalog.API.CatalogApi.GetItemById(System.Int32)' -> 'CatalogApi.GetItemById(Int32)'."""
    body = symbol_id.split("|", 1)[-1]
    body = body[2:] if len(body) > 2 and body[1] == ":" else body
    name, _, params = body.partition("(")
    name = ".".join(name.split(".")[-2:])
    if params:
        params = ",".join(p.split(".")[-1] for p in params.rstrip(")").split(","))
        return f"{name}({params})"
    return name


# ------------------------------------------------------------------ API handlers

def api_summary(_: dict) -> dict:
    g = STATE.graph
    doc = g.doc
    by = {}
    for c in doc["chunks"]:
        key = f"{c['repo']}|{c['kind']}{' (outline)' if c['skeleton'] else ''}"
        by[key] = by.get(key, 0) + 1
    try:
        col = STATE.collection
        sample = col.get(limit=1, include=["embeddings"])
        dims = len(sample["embeddings"][0]) if len(sample["ids"]) else 0
        index = {"count": col.count(), "dimensions": dims, "metric": (col.metadata or {}).get("hnsw:space", "l2"),
                 "path": "data/index/chroma", "embedding_model": get_settings().embedding_model}
    except Exception as e:  # noqa: BLE001 - shown in the UI
        index = {"error": str(e)}
    return {
        "generated_at": doc["generated_at"],
        "repos": doc["repos"],
        "graph": g.summary(),
        "projects": doc["projects"],
        "chunks_by": [{"repo": k.split("|")[0], "kind": k.split("|")[1], "count": v} for k, v in sorted(by.items())],
        "chunk_total": len(doc["chunks"]),
        "index": index,
    }


def api_chunks(_: dict) -> list:
    g = STATE.graph
    try:
        embedded = set(STATE.collection.get(include=[])["ids"])
    except Exception:  # noqa: BLE001
        embedded = set()
    return [{
        "id": c["id"], "symbol": short(c["symbol"]), "repo": c["repo"], "assembly": c["assembly"],
        "file": c["file"], "start_line": c["start_line"], "end_line": c["end_line"], "kind": c["kind"],
        "skeleton": c["skeleton"], "chars": len(c["text"]), "embedded": c["id"] in embedded,
    } for c in g.doc["chunks"]]


def api_chunk(q: dict) -> dict:
    g = STATE.graph
    cid = q["id"]
    chunk = next(c for c in g.doc["chunks"] if c["id"] == cid)
    symbol = g.g.nodes.get(chunk["symbol"], {})
    out = {"chunk": chunk, "symbol": {k: symbol.get(k) for k in ("id", "kind", "display", "repo", "file", "is_test")},
           "embedding_text": embedding_text(chunk, symbol.get("display")), "vector": None, "neighbors": []}
    col = STATE.collection
    rec = col.get(ids=[cid], include=["embeddings", "metadatas"])
    if rec["ids"]:
        vec = np.asarray(rec["embeddings"][0], dtype=float)
        out["vector"] = {"dimensions": int(vec.size), "norm": round(float(np.linalg.norm(vec)), 4),
                         "first": [round(float(x), 4) for x in vec[:32]], "metadata": rec["metadatas"][0]}
        res = col.query(query_embeddings=[vec.tolist()], n_results=7, include=["metadatas", "distances"])
        for nid, meta, dist in zip(res["ids"][0], res["metadatas"][0], res["distances"][0]):
            if nid != cid:
                out["neighbors"].append({"id": nid, "symbol": short(meta["symbol"]), "repo": meta["repo"],
                                         "file": meta["file"], "score": round(1 - dist, 3)})
    return out


def api_projection(_: dict) -> dict:
    with STATE.lock:
        if STATE._projection is None:
            data = STATE.collection.get(include=["embeddings", "metadatas"])
            if not data["ids"]:
                return {"points": []}
            X = np.asarray(data["embeddings"], dtype=float)
            Xc = X - X.mean(axis=0)
            _, s, vt = np.linalg.svd(Xc, full_matrices=False)
            xy = Xc @ vt[:2].T
            explained = (s[:2] ** 2 / (s ** 2).sum()).round(3).tolist()
            STATE._projection = {
                "explained": explained,
                "points": [{"id": i, "x": float(p[0]), "y": float(p[1]), "repo": m["repo"], "kind": m["kind"],
                            "skeleton": m["skeleton"], "symbol": short(m["symbol"]), "file": m["file"]}
                           for i, p, m in zip(data["ids"], xy, data["metadatas"])],
            }
        return STATE._projection


def api_search(q: dict) -> list:
    hits = search(q["q"], k=int(q.get("k", 8)), repo=q.get("repo") or None)
    return [{"id": h.chunk_id, "symbol": short(h.symbol), "repo": h.repo, "file": h.file, "start_line": h.start_line,
             "end_line": h.end_line, "kind": h.kind, "score": h.score, "text": h.text} for h in hits]


def api_find(q: dict) -> list:
    g = STATE.graph
    return [{"id": n, "short": short(n), "kind": g.g.nodes[n]["kind"], "repo": g.g.nodes[n]["repo"],
             "display": g.g.nodes[n]["display"]} for n in g.find(q["q"], limit=25)]


def api_impact(q: dict) -> dict:
    g = STATE.graph
    sid = q["id"]
    hits = g.dependents(sid, include_container=q.get("container", "1") == "1")

    def row(h):
        node = g.g.nodes[h.id]
        label = node.get("name") if node.get("type") == "endpoint" else short(h.id)
        return {"id": h.id, "short": label, "depth": h.depth, "kind": h.kind, "repo": node.get("repo"),
                "node_type": node.get("type"), "is_test": bool(node.get("is_test")),
                "path": [g.g.nodes[p].get("name") if g.g.nodes[p].get("type") == "endpoint" else short(p)
                         for p in g.path(h.id, hits)]}

    rows = sorted((row(h) for h in hits.values()), key=lambda r: (r["depth"], r["repo"] or "", r["short"]))
    node = g.g.nodes[sid]
    return {"symbol": {"id": sid, "short": short(sid), "display": node["display"], "repo": node["repo"],
                       "package": g.package_of(sid)},
            "consumers": g.consumers_of(g.package_of(sid)) if g.package_of(sid) else [],
            "dependents": rows, "tests": [r for r in rows if r["is_test"]]}


# ------------------------------------------------------------------ runs of Approach A (rag) and B (agent)

def api_runs(_: dict) -> list:
    """Saved runs of both approaches, newest first (file names start with a UTC timestamp)."""
    if not runs.RUNS_DIR.exists():
        return []
    out = []
    for path in sorted(runs.RUNS_DIR.glob("*.json"), reverse=True):
        try:
            r = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if r.get("approach") not in APPROACHES:
            continue
        plan = r.get("plan") or {}
        out.append({"name": path.name, "approach": r["approach"], "started_at": r.get("started_at"),
                    "case_id": r.get("case_id"),
                    "request": r.get("request"), "model": r.get("model"), "k": r.get("k"),
                    "tool_calls": r.get("tool_calls", 0), "latency_s": r.get("latency_s"),
                    "error": bool(r.get("error")), "files": len(plan.get("files_to_change", [])),
                    "breakpoints": len(plan.get("breakpoints", [])),
                    "unknown_files": len(r.get("unknown_files") or [])})
    return out


def _with_chunk_symbols(record: dict, name: str | None) -> dict:
    """Wrap a run record for the page, naming each retrieved chunk's symbol if the chunk is still in the index.

    Wrapped as {"run": ...} because the record has its own `error` field, which the page would read as a failed call.
    """
    try:
        symbols = {c["id"]: c["symbol"] for c in STATE.graph.doc["chunks"]}
    except FileNotFoundError:
        symbols = {}
    for hit in record.get("retrieved", []):
        hit["symbol"] = short(symbols[hit["id"]]) if hit["id"] in symbols else None
        hit["in_index"] = hit["id"] in symbols
    return {"name": name, "run": record}


def api_run(q: dict) -> dict:
    name = q.get("name", "")
    if not RUN_NAME.match(name):
        raise ValueError(f"not a run file name: {name!r}")
    path = runs.RUNS_DIR / name
    if not path.is_file():
        raise ValueError(f"no such run: {name}")
    return _with_chunk_symbols(json.loads(path.read_text()), name)


def api_start(body: dict, runners: dict[str, Callable[..., runs.RunRecord]] | None = None) -> dict:
    """Runs Approach A or B on one request and returns the saved record. Calls OpenAI unless runners are injected."""
    runners = runners or {"rag": rag_baseline.run, "agent": agent.run}
    approach = body.get("approach", "rag")
    if approach not in APPROACHES:
        raise ValueError(f"approach must be one of {', '.join(APPROACHES)}")
    request = str(body.get("request", "")).strip()
    if not request:
        raise ValueError("the change request is empty")
    if len(request) > MAX_REQUEST_CHARS:
        raise ValueError(f"the change request is longer than {MAX_REQUEST_CHARS} characters")
    if approach == "rag":
        option, default, top = "k", rag_baseline.DEFAULT_K, MAX_K
    else:
        option, default, top = "max_tool_calls", agent.DEFAULT_MAX_TOOL_CALLS, MAX_TOOL_CALLS
    try:
        value = int(body.get(option, default))
    except (TypeError, ValueError):
        raise ValueError(f"{option} must be a whole number") from None
    if not 1 <= value <= top:
        raise ValueError(f"{option} must be between 1 and {top}")
    case_id = body.get("case") or None
    if case_id is not None:
        score.case_dir(case_id)
    record = runners[approach](request, **{option: value}, case_id=case_id)
    return _with_chunk_symbols(asdict(record), Path(record.saved_to).name if record.saved_to else None)


# ------------------------------------------------------------------ eval cases and the sandbox

def _result_summary(path: Path) -> dict:
    r = json.loads(path.read_text())
    return {"name": path.name, "case": r["case"], "phase": r["phase"], "passed": r["passed"], "error": r["error"],
            "started_at": r["started_at"], "latency_s": r["latency_s"], "compile_errors": len(r["compile_errors"]),
            "failed_tests": len(r["failed_tests"]), "breakpoints": len(r["breakpoints"]),
            "tests_passed": sum(p["passed"] for p in r["test_projects"]),
            "tests_total": sum(p["total"] for p in r["test_projects"])}


def api_cases(_: dict) -> list:
    """Every case with its newest core and full result and whether it has a usable answer key."""
    out = []
    for case in score.list_cases():
        latest = {}
        for phase in ("core", "full"):
            path = score.latest_result(case["id"], phase, sandbox.RESULTS_DIR)
            latest[phase] = _result_summary(path) if path else None
        try:
            score.load_key(score.case_dir(case["id"]))
            key = {"ready": True, "reason": None}
        except ValueError as e:
            key = {"ready": False, "reason": str(e)}
        out.append({**case, "latest": latest, "key": key})
    return out


def api_case(q: dict) -> dict:
    """One case with the text of its patches."""
    path = score.case_dir(q.get("id", ""))
    meta = next(c for c in score.list_cases() if c["id"] == path.name)
    patches = {}
    for phase in ("core", "fix"):
        patches[phase] = {}
        for patch in sorted((path / phase).glob("*.patch")):
            text = patch.read_text(encoding="utf-8", errors="replace")
            patches[phase][patch.stem] = text if len(text) <= MAX_PATCH_CHARS else text[:MAX_PATCH_CHARS] + "\n... (cut)"
    return {**meta, "patches": patches}


def api_sandbox_results(q: dict) -> list:
    """Saved sandbox results, newest first, optionally for one case."""
    if not sandbox.RESULTS_DIR.exists():
        return []
    case = q.get("case") or None
    out = []
    for path in sorted(sandbox.RESULTS_DIR.glob("*.json"), reverse=True):
        if not RESULT_NAME.match(path.name):
            continue
        try:
            summary = _result_summary(path)
        except (OSError, json.JSONDecodeError, KeyError):
            continue
        if case is None or summary["case"] == case:
            out.append(summary)
    return out


def api_sandbox_result(q: dict) -> dict:
    name = q.get("name", "")
    path = sandbox.RESULTS_DIR / name
    if not RESULT_NAME.match(name) or not path.is_file():
        raise ValueError(f"no such sandbox result: {name!r}")
    return {"name": name, "result": json.loads(path.read_text())}


@dataclass
class Job:
    """One background `python -m cda.sandbox run`; the page polls it."""
    id: str
    case: str
    phase: str
    skip_host: bool
    started_at: str
    status: str = "running"          # running, done, failed
    returncode: int | None = None
    log: list[str] = field(default_factory=list)
    results: list[str] = field(default_factory=list)

    def view(self) -> dict:
        return {"id": self.id, "case": self.case, "phase": self.phase, "skip_host": self.skip_host,
                "started_at": self.started_at, "status": self.status, "returncode": self.returncode,
                "log": self.log[-MAX_JOB_LOG_LINES:], "results": self.results}


class Jobs:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.jobs: dict[str, Job] = {}

    def running(self) -> Job | None:
        return next((j for j in self.jobs.values() if j.status == "running"), None)


JOBS = Jobs()


def sandbox_command(case_path: Path, phase: str, skip_host: bool) -> list[str]:
    return ([sys.executable, "-u", "-m", "cda.sandbox", "run", str(case_path), "--phase", phase]
            + (["--skip-host"] if skip_host else []))


def _follow(job: Job, proc, before: set[str]) -> None:
    for line in proc.stdout:
        job.log.append(line.rstrip("\n"))
        if len(job.log) > 2 * MAX_JOB_LOG_LINES:
            del job.log[:MAX_JOB_LOG_LINES]
    job.returncode = proc.wait()
    after = {p.name for p in sandbox.RESULTS_DIR.glob(f"*-{job.case}-*.json")} if sandbox.RESULTS_DIR.exists() else set()
    job.results = sorted(after - before)
    job.status = "done" if job.returncode == 0 else "failed"


def api_sandbox_start(body: dict, popen: Callable = subprocess.Popen) -> dict:
    """Starts the sandbox on a case in the background (one run at a time) and returns the job to poll."""
    path = score.case_dir(body.get("case", ""))
    phase = body.get("phase", "both")
    if phase not in SANDBOX_PHASES:
        raise ValueError(f"phase must be one of {', '.join(SANDBOX_PHASES)}")
    skip_host = bool(body.get("skip_host", False))
    with JOBS.lock:
        if (busy := JOBS.running()) is not None:
            raise ValueError(f"a sandbox run is already in progress ({busy.case}); wait for it to finish")
        job = Job(id=uuid.uuid4().hex[:12], case=path.name, phase=phase, skip_host=skip_host,
                  started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        JOBS.jobs[job.id] = job
    before = {p.name for p in sandbox.RESULTS_DIR.glob(f"*-{job.case}-*.json")} if sandbox.RESULTS_DIR.exists() else set()
    env = {k: v for k, v in os.environ.items() if not k.startswith("OPENAI_")}   # the sandbox never needs the key
    try:
        proc = popen(sandbox_command(path, phase, skip_host), cwd=ROOT, stdout=subprocess.PIPE,
                     stderr=subprocess.STDOUT, text=True, env=env)
    except Exception as e:  # noqa: BLE001 - reported on the job
        job.status, job.log = "failed", [f"could not start the sandbox: {type(e).__name__}: {e}"]
        return job.view()
    threading.Thread(target=_follow, args=(job, proc, before), daemon=True).start()
    return job.view()


def api_sandbox_job(q: dict) -> dict:
    """A job by id, or (no id) the running job or the newest one."""
    if job_id := q.get("id"):
        if job_id not in JOBS.jobs:
            raise ValueError(f"no such job: {job_id!r}")
        return {"job": JOBS.jobs[job_id].view()}
    job = JOBS.running() or max(JOBS.jobs.values(), key=lambda j: j.started_at, default=None)
    return {"job": job.view() if job else None}


# ------------------------------------------------------------------ scoring

def api_scores(q: dict) -> dict:
    report = score.score_all(only=q.get("case") or None)
    return {**report.__dict__, "cases": score.list_cases()}


def api_link(body: dict) -> dict:
    case_id = body.get("case") or None
    record = score.link(str(body.get("run", "")), case_id)
    return {"run": body.get("run"), "case_id": record["case_id"]}


def api_ingest(q: dict) -> dict:
    cmd = [sys.executable, "-m", "cda.ingest"] + (["--skip-embed"] if q.get("skip_embed") == "1" else [])
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    STATE.reset()
    return {"returncode": proc.returncode, "log": (proc.stdout + proc.stderr)[-20000:]}


ROUTES = {"/api/summary": api_summary, "/api/chunks": api_chunks, "/api/chunk": api_chunk,
          "/api/projection": api_projection, "/api/search": api_search, "/api/find": api_find,
          "/api/impact": api_impact, "/api/runs": api_runs, "/api/run": api_run, "/api/cases": api_cases,
          "/api/case": api_case, "/api/sandbox/results": api_sandbox_results, "/api/sandbox/result": api_sandbox_result,
          "/api/sandbox/job": api_sandbox_job, "/api/scores": api_scores}
# POST endpoints that take a JSON body. A JSON content type forces a CORS preflight, which this server never
# answers, so another website open in the browser cannot start a paid OpenAI run or a sandbox run through them.
JSON_POSTS = {"/api/run": "api_start", "/api/sandbox": "api_sandbox_start", "/api/link": "api_link"}


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, fn, query: dict) -> None:
        try:
            self._send(200, json.dumps(fn(query)).encode(), "application/json")
        except ValueError as e:  # bad input from the page
            self._send(400, json.dumps({"error": str(e)}).encode(), "application/json")
        except Exception as e:  # noqa: BLE001 - surface errors to the page
            self._send(500, json.dumps({"error": f"{type(e).__name__}: {e}"}).encode(), "application/json")

    def do_GET(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path in ("/", "/index.html"):
            self._send(200, INDEX_HTML.read_bytes(), "text/html; charset=utf-8")
        elif url.path in ROUTES:
            self._json(ROUTES[url.path], query)
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        if url.path == "/api/ingest":
            self._json(api_ingest, {k: v[0] for k, v in parse_qs(url.query).items()})
        elif url.path in JSON_POSTS:
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                self._send(415, b'{"error": "send application/json"}', "application/json")
                return
            length = min(int(self.headers.get("Content-Length") or 0), 64_000)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                self._send(400, b'{"error": "body is not JSON"}', "application/json")
                return
            # looked up at call time so tests can replace the handler
            self._json(globals()[JSON_POSTS[url.path]], body if isinstance(body, dict) else {})
        else:
            self._send(404, b"not found", "text/plain")

    def log_message(self, fmt: str, *args) -> None:
        pass  # keep the terminal quiet


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"code-dependency-agent UI on http://{HOST}:{PORT}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
