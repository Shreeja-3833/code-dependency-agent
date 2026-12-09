"""Dependency graph over the three eShop repos, built from ingestion/CodeGraph's JSON output.

Nodes
    <assembly>|<doc id>     a C# symbol (type, method, property, ...), e.g.
                            "Catalog.Contracts|P:eShop.Catalog.Contracts.IntegrationEvents.OrderStockConfirmedIntegrationEvent.OrderId"
    endpoint:<id>           an HTTP endpoint (MapGet/MapPost/...)
Edges (source depends on target)
    calls, creates, accesses, uses_type, inherits, implements, overrides, subscribes   from Roslyn
    routes_to     endpoint -> handler method
    http_calls    test code -> endpoint, matched from the URL string the test sends
    flows_to      data flow, not a dependency: a property/field read in an argument or assignment -> the
                  method, constructor, property or field it is passed into (Event.UserName -> Buyer..ctor).
                  Not walked by dependents(); see flows_from().

"What breaks if X changes" is a reverse walk: everything with a path to X. Two refinements:
- virtual dispatch: a caller of IFoo.Bar is affected by a change to Foo.Bar, so the walk also steps
  from an implementation to the interface/base member it implements/overrides;
- a type's members: changing a type (rename, delete) affects users of any of its members.
"""
from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import networkx as nx

DEPENDENCY_KINDS = {"calls", "creates", "accesses", "uses_type", "inherits", "implements", "overrides",
                    "subscribes", "routes_to", "http_calls"}
DISPATCH_KINDS = {"implements", "overrides"}


@dataclass(frozen=True)
class Hit:
    id: str
    depth: int          # 1 = references the changed symbol directly
    via: str | None     # the node it was reached from
    kind: str | None    # edge kind on that step


class CodeGraph:
    def __init__(self, doc: dict):
        self.doc = doc
        self.g = nx.MultiDiGraph()
        self.projects = {p["assembly"]: p for p in doc["projects"]}
        for s in doc["symbols"]:
            self.g.add_node(s["id"], type="symbol", **s)
        for e in doc["edges"]:
            self.g.add_edge(e["source"], e["target"], kind=e["kind"], count=e["count"])
        self.endpoints = {f"endpoint:{e['id']}": e for e in doc["endpoints"]}
        for node, e in self.endpoints.items():
            self.g.add_node(node, **{**e, "type": "endpoint", "name": f"{e['http_method']} {e['route']}"})
            if e["handler"]:
                self.g.add_edge(node, e["handler"], kind="routes_to", count=1)
        self.unmatched_http_calls = []
        for call in doc["test_http_calls"]:
            matches = self.match_endpoints(call["url"], call["http_method"])
            if not matches:
                self.unmatched_http_calls.append(call)
            for node in matches:
                self.g.add_edge(call["caller"], node, kind="http_calls", count=1)
        self._members: dict[str, list[str]] = {}
        self._by_file: dict[tuple[str, str], list[str]] = {}
        for s in doc["symbols"]:
            if s["container"]:
                self._members.setdefault(s["container"], []).append(s["id"])
            if s.get("file"):
                self._by_file.setdefault((s["repo"], s["file"]), []).append(s["id"])

    @classmethod
    def load(cls, path: str | Path) -> "CodeGraph":
        return cls(json.loads(Path(path).read_text()))

    # ---------------------------------------------------------------- lookup

    def symbol(self, node: str) -> dict:
        return self.g.nodes[node]

    def find(self, text: str, kinds: set[str] | None = None, limit: int = 20) -> list[str]:
        """Symbols whose name or signature contains `text` (case-insensitive); exact names first."""
        t = text.lower()
        hits = [n for n, a in self.g.nodes(data=True)
                if a.get("type") == "symbol" and (kinds is None or a["kind"] in kinds)
                and (t in a["name"].lower() or t in a["display"].lower())]
        hits.sort(key=lambda n: (self.g.nodes[n]["name"].lower() != t, len(self.g.nodes[n]["display"])))
        return hits[:limit]

    def symbols_in_file(self, repo: str, file: str) -> list[str]:
        """Symbols declared in a repo-relative file (types and their members)."""
        return list(self._by_file.get((repo, file), []))

    def file_of(self, node: str) -> tuple[str, str] | None:
        """(repo, file) that declares a symbol; None for endpoints and symbols without a file."""
        a = self.g.nodes[node] if node in self.g else {}
        return (a["repo"], a["file"]) if a.get("type") == "symbol" and a.get("file") else None

    def members(self, type_id: str) -> list[str]:
        """Members of a type, including nested types' members."""
        out = []
        for m in self._members.get(type_id, []):
            out.append(m)
            out.extend(self.members(m))
        return out

    # ---------------------------------------------------------------- impact

    def dependents(self, changed: str | list[str], include_members: bool = True,
                   include_container: bool = True, max_depth: int | None = None) -> dict[str, Hit]:
        """Everything that (transitively) depends on the changed symbols, with its shortest distance.

        include_members:   a changed type also changes its members (rename/delete the class).
        include_container: a changed member also changes its type's shape, which affects code that
                           serializes, reflects over or constructs the whole type (kind "member_of",
                           one step further out than direct references).
        """
        starts = [changed] if isinstance(changed, str) else list(changed)
        if include_members:
            starts = starts + [m for s in starts for m in self.members(s)]
        seen: dict[str, Hit] = {}
        queue = deque((s, 0) for s in starts if s in self.g)
        start_set = set(starts)
        if include_container:
            for s in list(start_set):
                container = self.g.nodes[s].get("container") if s in self.g else None
                if container and container in self.g and container not in start_set and container not in seen:
                    seen[container] = Hit(container, 1, s, "member_of")
                    queue.append((container, 1))
        while queue:
            node, depth = queue.popleft()
            if max_depth is not None and depth >= max_depth:
                continue
            # Virtual dispatch: callers of the interface/base member are affected too (same depth).
            for _, base, data in self.g.out_edges(node, data=True):
                if data["kind"] in DISPATCH_KINDS and base not in seen and base not in start_set:
                    seen[base] = Hit(base, depth, node, data["kind"])
                    queue.appendleft((base, depth))
            for src, _, data in self.g.in_edges(node, data=True):
                if data["kind"] in DEPENDENCY_KINDS and src not in seen and src not in start_set:
                    seen[src] = Hit(src, depth + 1, node, data["kind"])
                    queue.append((src, depth + 1))
        return seen

    def flows_from(self, type_id: str) -> dict[str, list[str]]:
        """Where a type's data goes: {target member -> [this type's properties/fields passed into it]}."""
        own = {type_id, *self.members(type_id)}
        out: dict[str, list[str]] = {}
        for member in own:
            for _, target, kind in self.g.out_edges(member, data="kind"):
                if kind == "flows_to" and target not in own and self.g.nodes[target].get("type") == "symbol":
                    out.setdefault(target, []).append(member)
        return out

    def covering_tests(self, changed: str | list[str]) -> list[Hit]:
        """Test methods that reach the changed symbols through calls, references or HTTP, closest first."""
        hits = [h for h in self.dependents(changed).values()
                if self.g.nodes[h.id].get("type") == "symbol" and self.g.nodes[h.id].get("is_test")]
        return sorted(hits, key=lambda h: (h.depth, h.id))

    def path(self, hit_id: str, hits: dict[str, Hit]) -> list[str]:
        """The chain from a dependent back to the changed symbol, e.g. for explaining a breakpoint."""
        chain = [hit_id]
        while (h := hits.get(chain[-1])) is not None and h.via is not None:
            chain.append(h.via)
        return chain

    # ---------------------------------------------------------------- repos and packages

    def repo_of(self, node: str) -> str | None:
        return self.g.nodes[node].get("repo") if node in self.g else None

    def publisher_of(self, package_id: str) -> dict | None:
        """The project (and repo) that produces a NuGet package."""
        return next((p for p in self.doc["projects"]
                     if p["package_id"] and p["package_id"].lower() == package_id.lower()), None)

    def consumers_of(self, package_id: str) -> list[dict]:
        """Projects that reference a package, with the version each one pins."""
        out = []
        for p in self.doc["projects"]:
            for ref in p["package_refs"]:
                if ref["id"].lower() == package_id.lower():
                    out.append({"repo": p["repo"], "project": p["assembly"], "version": ref["version"],
                                "is_test": p["is_test"]})
        return out

    def package_of(self, node: str) -> str | None:
        """The NuGet package a symbol ships in, if its project is packed."""
        assembly = node.split("|", 1)[0]
        project = self.projects.get(assembly)
        return project["package_id"] if project else None

    # ---------------------------------------------------------------- endpoints

    def match_endpoints(self, url: str, http_method: str | None) -> list[str]:
        """Endpoints whose route template matches a URL a test sends, e.g. /api/catalog/items/1."""
        path = url.split("?", 1)[0].strip("/").lower()
        segments = [s for s in path.split("/") if s]
        out = []
        for node, e in self.endpoints.items():
            if http_method and e["http_method"] != http_method:
                continue
            if _route_matches(e["route"], segments):
                out.append(node)
        return out

    def summary(self) -> dict:
        kinds: dict[str, int] = {}
        for _, _, k in self.g.edges(data="kind"):
            kinds[k] = kinds.get(k, 0) + 1
        return {
            "symbols": sum(1 for _, t in self.g.nodes(data="type") if t == "symbol"),
            "tests": sum(1 for _, a in self.g.nodes(data=True) if a.get("is_test")),
            "endpoints": len(self.endpoints),
            "edges": dict(sorted(kinds.items())),
            "test_http_calls": len(self.doc["test_http_calls"]),
            "unmatched_test_http_calls": len(self.unmatched_http_calls),
        }


_PARAM = re.compile(r"^\{[^}]*\}$")


def _is_optional(seg: str) -> bool:
    return bool(_PARAM.match(seg)) and seg.endswith("?}")


def _route_matches(route: str, segments: list[str]) -> bool:
    """Match URL segments against an ASP.NET route template ({id:int}, {brandId?}, ...).

    A segment "{x}" comes from an interpolated string in a test and matches anything.
    """
    template = [s for s in route.strip("/").lower().split("/") if s]
    for j, seg in enumerate(template):
        if j >= len(segments):
            return all(_is_optional(t) for t in template[j:])
        value = segments[j]
        if _PARAM.match(seg):
            if ":int" in seg and value != "{x}" and not value.lstrip("-").isdigit():
                return False
            continue
        if value != seg and value != "{x}":
            return False
    return len(segments) == len(template)
