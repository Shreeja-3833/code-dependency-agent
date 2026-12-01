"""Ingestion pipeline: Roslyn extraction -> dependency graph -> vector index.

    1. ingestion/CodeGraph (C#, Roslyn) reads data/repos/* and writes data/index/codegraph.json
    2. cda.graph loads it into NetworkX and links tests to the endpoints they call
    3. cda.vector_index embeds the code chunks into Chroma (data/index/chroma); unchanged chunks are skipped

Re-run after any commit in the repos. The repos must be restored first (scripts/bootstrap.py).

Usage:  .venv/bin/python -m cda.ingest [--skip-extract] [--skip-embed]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys

from cda.config import ROOT
from cda.graph import CodeGraph

REPOS = ROOT / "data" / "repos"
CODEGRAPH_JSON = ROOT / "data" / "index" / "codegraph.json"
TOOL = ROOT / "ingestion" / "CodeGraph"


def extract() -> None:
    cmd = ["dotnet", "run", "--project", str(TOOL), "-c", "Release", "--",
           "--repos", str(REPOS), "--out", str(CODEGRAPH_JSON)]
    print("$", " ".join(cmd), flush=True)
    if subprocess.run(cmd, cwd=ROOT).returncode != 0:
        sys.exit("CodeGraph extraction failed")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--skip-extract", action="store_true", help="reuse the existing codegraph.json")
    parser.add_argument("--skip-embed", action="store_true", help="do not (re)build the vector index")
    args = parser.parse_args()

    if not args.skip_extract:
        extract()
    doc = json.loads(CODEGRAPH_JSON.read_text())
    graph = CodeGraph(doc)
    print("graph:", json.dumps(graph.summary(), indent=2))
    for call in graph.unmatched_http_calls:
        print(f"  unmatched test HTTP call: {call['http_method']} {call['url']} ({call['repo']}/{call['file']}:{call['line']})")

    if not args.skip_embed:
        from cda.vector_index import build_index
        print("vector index:", build_index(doc))


if __name__ == "__main__":
    main()
