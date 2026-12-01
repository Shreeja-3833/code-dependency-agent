"""Makeshift local UI for inspecting ingestion output: chunks, the vector index and graph queries.

Usage:  .venv/bin/python -m cda.ui            then open http://127.0.0.1:8765
Serves on localhost only. Reads data/index/codegraph.json and data/index/chroma; the Search tab
and the "Run ingest" button call OpenAI (embeddings), everything else is local.
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np

from cda.config import ROOT, get_settings
from cda.graph import CodeGraph
from cda.ingest import CODEGRAPH_JSON
from cda.vector_index import _collection, embedding_text, search

HOST, PORT = "127.0.0.1", 8765
INDEX_HTML = Path(__file__).with_name("index.html")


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


def api_ingest(q: dict) -> dict:
    cmd = [sys.executable, "-m", "cda.ingest"] + (["--skip-embed"] if q.get("skip_embed") == "1" else [])
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    STATE.reset()
    return {"returncode": proc.returncode, "log": (proc.stdout + proc.stderr)[-20000:]}


ROUTES = {"/api/summary": api_summary, "/api/chunks": api_chunks, "/api/chunk": api_chunk,
          "/api/projection": api_projection, "/api/search": api_search, "/api/find": api_find,
          "/api/impact": api_impact}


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
