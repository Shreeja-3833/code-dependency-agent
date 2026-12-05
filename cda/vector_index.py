"""Vector index of class- and method-level code chunks (Chroma, embedded in-process).

Each chunk from ingestion/CodeGraph is embedded with a short header naming its repo, project, file and
symbol, so a query like "rename OrderId on the stock confirmed event" can land on the right file even
when the code itself never says "stock confirmed". Re-indexing only embeds chunks whose text changed.

Usage:  .venv/bin/python -m cda.vector_index "where is the order stock confirmed event handled?"
"""
from __future__ import annotations

import hashlib
import sys
import threading
from dataclasses import dataclass

import chromadb
from chromadb.config import Settings as ChromaSettings
from openai import OpenAI

from cda.config import Settings, get_settings

COLLECTION = "code_chunks"
# Chroma's client set-up is not thread-safe (two threads creating a client at once fail with a KeyError on the
# path). The agent runs tool calls in parallel and the UI serves requests on threads, so Chroma access is serialised.
_CHROMA_LOCK = threading.RLock()
EMBED_BATCH = 100


@dataclass(frozen=True)
class SearchHit:
    chunk_id: str
    symbol: str
    repo: str
    file: str
    start_line: int
    end_line: int
    kind: str
    score: float       # cosine similarity, higher is closer
    text: str


def embedding_text(chunk: dict, display: str | None) -> str:
    header = (f"// repo: {chunk['repo']}  project: {chunk['assembly']}  file: {chunk['file']} "
              f"(lines {chunk['start_line']}-{chunk['end_line']})\n")
    if display:
        header += f"// symbol: {display}\n"
    if chunk["skeleton"]:
        header += "// outline only: method bodies are indexed as separate chunks\n"
    return header + chunk["text"]


def _client(settings: Settings) -> chromadb.ClientAPI:
    path = settings.data_dir / "index" / "chroma"
    path.mkdir(parents=True, exist_ok=True)
    return chromadb.PersistentClient(path=str(path), settings=ChromaSettings(anonymized_telemetry=False))


def _collection(settings: Settings):
    with _CHROMA_LOCK:
        return _client(settings).get_or_create_collection(COLLECTION, metadata={"hnsw:space": "cosine"})


def _embed(openai: OpenAI, model: str, texts: list[str]) -> list[list[float]]:
    out: list[list[float]] = []
    for i in range(0, len(texts), EMBED_BATCH):
        response = openai.embeddings.create(model=model, input=texts[i:i + EMBED_BATCH])
        out.extend(d.embedding for d in response.data)
    return out


def build_index(doc: dict, settings: Settings | None = None) -> dict:
    """Upsert every chunk; embed only new or changed ones; drop chunks that no longer exist."""
    settings = settings or get_settings()
    collection = _collection(settings)
    displays = {s["id"]: s["display"] for s in doc["symbols"]}

    wanted = {}
    for c in doc["chunks"]:
        text = embedding_text(c, displays.get(c["symbol"]))
        digest = hashlib.sha256(f"{settings.embedding_model}\n{text}".encode()).hexdigest()
        wanted[c["id"]] = (c, text, digest)

    existing = collection.get(include=["metadatas"])
    have = {i: m.get("hash") for i, m in zip(existing["ids"], existing["metadatas"])}
    stale = [i for i in have if i not in wanted]
    todo = [cid for cid, (_, _, digest) in wanted.items() if have.get(cid) != digest]

    if stale:
        collection.delete(ids=stale)
    if todo:
        openai = OpenAI(api_key=settings.openai_api_key)
        texts = [wanted[cid][1] for cid in todo]
        vectors = _embed(openai, settings.embedding_model, texts)
        collection.upsert(
            ids=todo,
            embeddings=vectors,
            documents=texts,
            metadatas=[{
                "symbol": wanted[cid][0]["symbol"],
                "repo": wanted[cid][0]["repo"],
                "assembly": wanted[cid][0]["assembly"],
                "file": wanted[cid][0]["file"],
                "start_line": wanted[cid][0]["start_line"],
                "end_line": wanted[cid][0]["end_line"],
                "kind": wanted[cid][0]["kind"],
                "skeleton": wanted[cid][0]["skeleton"],
                "hash": wanted[cid][2],
            } for cid in todo],
        )
    return {"chunks": len(wanted), "embedded": len(todo), "unchanged": len(wanted) - len(todo), "deleted": len(stale)}


def search(query: str, k: int = 8, repo: str | None = None, settings: Settings | None = None) -> list[SearchHit]:
    settings = settings or get_settings()
    vector = _embed(OpenAI(api_key=settings.openai_api_key), settings.embedding_model, [query])[0]  # outside the lock
    with _CHROMA_LOCK:
        collection = _collection(settings)
        result = collection.query(query_embeddings=[vector], n_results=k, where={"repo": repo} if repo else None,
                                  include=["metadatas", "documents", "distances"])
    hits = []
    for cid, meta, text, distance in zip(result["ids"][0], result["metadatas"][0], result["documents"][0],
                                         result["distances"][0]):
        hits.append(SearchHit(cid, meta["symbol"], meta["repo"], meta["file"], meta["start_line"],
                              meta["end_line"], meta["kind"], round(1 - distance, 3), text))
    return hits


if __name__ == "__main__":
    question = " ".join(sys.argv[1:]) or "where is the order stock confirmed event handled?"
    for h in search(question):
        print(f"{h.score:.3f}  {h.repo}/{h.file}:{h.start_line}-{h.end_line}  {h.symbol.split('|', 1)[1]}")
