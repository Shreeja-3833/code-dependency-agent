"""Approach B: a ReAct agent that explores the code with tools before answering.

    change request --> model <--> tools (search, graph, files) in a loop --> ImpactPlan

Same instructions, system overview and output schema as Approach A (cda/rag_baseline.py), on a stronger
model (OPENAI_AGENT_MODEL, gpt-4.1 by default; A stays on OPENAI_MODEL, see DECISIONS.md D-27). The other
difference is how code is found: A gets the k most similar chunks up front, B asks for what it
needs, follows the dependency graph and reads files. Tool calls are capped per request. Every run is
saved to data/runs/ with the full tool log.

Usage:  .venv/bin/python -m cda.agent "Add buyer phone number and email to orders"
"""
from __future__ import annotations

import argparse
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic_ai import Agent, ModelRetry, RunContext, capture_run_messages
from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.models import Model
from pydantic_ai.usage import UsageLimits

from cda import runs
from cda.config import get_settings
from cda.graph import CodeGraph, Hit
from cda.guards import OUTPUT_RETRIES, AnswerChecks
from cda.ingest import CODEGRAPH_JSON
from cda.prompts import BASE_INSTRUCTIONS, REPOS_DIR, known_file, system_overview, wrap_request
from cda.rag_baseline import print_record
from cda.runs import RunRecord, check_paths
from cda.schema import ImpactPlan
from cda.vector_index import SearchHit, search

Repo = Literal["catalog", "ordering", "contracts"]

DEFAULT_MAX_TOOL_CALLS = 12
SEARCH_K, MAX_SEARCH_K = 6, 15
MAX_LIST = 40               # rows returned by graph tools
MAX_READ_LINES = 250
MIN_READ_LINES = 150        # small windows are widened: each extra read is a full model round trip
CODE_PREVIEW_CHARS = 1000   # per search hit
NOTE_ITEMS = 5              # names per line of a graph note
SKIP_DIRS = {".git", "bin", "obj", "artifacts", "node_modules", "wwwroot"}

AGENT_INSTRUCTIONS = """\
You have tools to explore all three repos instead of a fixed set of code chunks.
- find_symbol and read_file attach graph notes to each type they show: whether it ships in a NuGet package (and so
  needs a version bump), who creates it, who reads its data, which of its fields are passed into which calls,
  where it is stored (EF mapping, migrations), and how many tests reach it. New data belongs where similar existing fields already go: follow the
  "passed into" notes to the place that receives them, and change only what carries or stores the new data.
- uses, dependents, covering_tests and package_info give the full lists when the notes are not enough. Run
  dependents or covering_tests on what you plan to change, so breakpoints and tests come from the graph.
- search_code finds code from a description; list_files finds files such as migrations or EF configurations.
- Make independent tool calls together in one turn: they run in parallel and save time.
Symbol arguments take a full id from a tool result, or a plain name if it is unique.
You have {max_tool_calls} tool calls in total, so batch independent calls and return the ImpactPlan as soon as it is supported.
Only name files and tests that a tool showed you.
"""


@dataclass
class Deps:
    graph: CodeGraph
    retriever: Callable[[str, int, str | None], list[SearchHit]]
    max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS
    calls: int = 0
    seen_chunks: dict[str, dict] = field(default_factory=dict)  # every chunk search_code returned, for the record
    done: dict[tuple, int] = field(default_factory=dict)         # (tool, args) -> call number, to catch repeats
    impact_checked: bool = False                                 # dependents or covering_tests was used
    noted: set[str] = field(default_factory=set)                 # types whose graph notes were already shown
    reminded: bool = False                                       # the one reminder to check impact was sent
    checks: AnswerChecks | None = None                           # shared answer checks (cda/guards.py)


# ------------------------------------------------------------------ helpers

def _spend(ctx: RunContext[Deps], *call) -> str | None:
    """Counts a tool call. Returns the message the tool should return instead of working: past the budget, or
    when the exact same call was already made (its result is still in the conversation)."""
    ctx.deps.calls += 1
    if ctx.deps.calls > ctx.deps.max_tool_calls:
        return f"Tool budget of {ctx.deps.max_tool_calls} calls is used up. Return the ImpactPlan now from what you have."
    if call in ctx.deps.done:
        return (f"You already made this exact call (call {ctx.deps.done[call]}); its result is above. "
                f"Use it, or ask for something new. {ctx.deps.max_tool_calls - ctx.deps.calls} calls left.")
    ctx.deps.done[call] = ctx.deps.calls
    return None


def _label(node: dict) -> str:
    """'eShop.Ordering.Domain.AggregatesModel.BuyerAggregate.Buyer.Buyer(string, string)' -> 'Buyer.Buyer(string, string)'."""
    if node.get("type") == "endpoint":
        return node["name"]
    display = node.get("display", "")
    name, paren, params = display.partition("(")
    return ".".join(name.split(".")[-2:]) + paren + params


def _sym(g: CodeGraph, node_id: str) -> dict:
    n = g.g.nodes[node_id]
    if n.get("type") == "endpoint":
        return {"id": node_id, "kind": "endpoint", "name": n["name"], "repo": n.get("repo"), "file": n.get("file")}
    out = {"id": node_id, "kind": n["kind"], "name": _label(n), "repo": n["repo"], "file": n["file"],
           "lines": f"{n['start_line']}-{n['end_line']}"}
    if n.get("is_test"):
        out["is_test"] = True
    return out


TYPE_KINDS = {"class", "record", "interface", "enum", "struct"}


def _resolve(g: CodeGraph, symbol: str) -> str | dict:
    """A full id, or a name that picks out one symbol (a type wins over its namesakes). Otherwise an error
    listing the candidates, so the model can pass an id next time."""
    if symbol in g.g and g.g.nodes[symbol].get("type") in ("symbol", "endpoint"):
        return symbol
    matches = g.find(symbol, limit=25)
    s = symbol.strip().lower()

    def plain(n: str) -> str:
        return _label(g.g.nodes[n]).split("(")[0].lower()

    exact = [m for m in matches if g.g.nodes[m]["name"].lower() == s or plain(m) == s or plain(m).endswith("." + s)]
    types = [m for m in exact if g.g.nodes[m]["kind"] in TYPE_KINDS]
    pick = exact if len(exact) == 1 else types if len(types) == 1 else (exact or matches)
    if len(pick) == 1:
        return pick[0]
    if not pick:
        return {"error": f"No symbol matches {symbol!r}. Try find_symbol or search_code."}
    return {"error": f"{symbol!r} matches {len(pick)} symbols; pass one of these ids.",
            "candidates": [_sym(g, m) for m in pick[:15]]}


def _names(g: CodeGraph, ids, exclude: set[str] = frozenset()) -> str:
    """'Order.AddOrderStartedDomainEvent (src/.../Order.cs), ...' for up to NOTE_ITEMS distinct symbols."""
    seen, out = set(), []
    for i in ids:
        if i in exclude or i in seen or g.g.nodes[i].get("type") != "symbol":
            continue
        seen.add(i)
        out.append(f"{_label(g.g.nodes[i]).split('(')[0]} ({g.g.nodes[i]['file']})")
    more = f", and {len(out) - NOTE_ITEMS} more" if len(out) > NOTE_ITEMS else ""
    return ", ".join(out[:NOTE_ITEMS]) + more


def _type_of(g: CodeGraph, node: str) -> str:
    """The type a member belongs to (the node itself if it is a type)."""
    while g.g.nodes[node].get("kind") not in TYPE_KINDS and g.g.nodes[node].get("container") in g.g:
        node = g.g.nodes[node]["container"]
    return node


def _flow_target(g: CodeGraph, node: str) -> str:
    n = g.g.nodes[node]
    name = _label(n).split("(")[0]
    if n["kind"] == "constructor":
        name = "new " + name.split(".")[-1] + "(...)"
    return f"{name} ({n['file']})"


def _storage(g: CodeGraph, type_id: str) -> str | None:
    """'stored with EF Core: ...' when the type is used by a *Context and mapped by an *EntityTypeConfiguration
    (EF Core naming conventions), plus the Migrations folder next to the context if there is one."""
    users = {_type_of(g, src) for src, _, d in g.g.in_edges(type_id, data=True) if d["kind"] == "uses_type"}
    names = {u: g.g.nodes[u]["name"] for u in users if g.g.nodes[u].get("type") == "symbol"}
    mappings = [u for u, name in names.items() if name.endswith("EntityTypeConfiguration")]
    contexts = [u for u, name in names.items() if name.endswith("Context") and not g.g.nodes[u].get("is_test")]
    if not mappings and not contexts:
        return None
    parts = [f"{g.g.nodes[u]['name']} ({g.g.nodes[u]['file']})" for u in contexts + mappings]
    text = "  stored with EF Core: " + ", ".join(parts)
    for ctx_type in contexts:
        node = g.g.nodes[ctx_type]
        folder = Path(node["file"]).parent / "Migrations"
        if (REPOS_DIR / node["repo"] / folder).is_dir():
            text += f"; a schema change (new or changed column) needs a new EF migration in {folder}/"
            break
    return text


def graph_notes(g: CodeGraph, type_id: str) -> str:
    """A few lines from the graph about one type, attached to find_symbol and read_file results so the model
    sees how the type connects without having to ask: package or internal, creators, which of its fields are
    passed into which calls (flows_to edges), where it is stored, what it creates, and how many tests reach it."""
    n = g.g.nodes[type_id]
    own = {type_id, *g.members(type_id)}
    package = g.package_of(type_id)
    lines = [f"- {_label(n)} ({n['kind']}, repo {n['repo']}): "
             + (f"ships in NuGet package {package}; changing its public shape needs a version bump and consumer updates."
                if package else "internal to its repo (its project is not packed): no package bump.")]
    creators = [src for src, _, d in g.g.in_edges(type_id, data=True) if d["kind"] == "creates"]
    creators += [src for m in own if g.g.nodes[m].get("kind") == "constructor"
                 for src, _, d in g.g.in_edges(m, data=True) if d["kind"] == "calls"]
    if text := _names(g, creators, own):
        lines.append(f"  created by: {text}")
    readers = [src for m in own if g.g.nodes[m].get("kind") in ("property", "field")
               for src, _, d in g.g.in_edges(m, data=True) if d["kind"] == "accesses" and src not in own]
    if text := _names(g, readers):
        lines.append(f"  its data is read by: {text}")
    flows = sorted(g.flows_from(type_id).items(), key=lambda kv: (-len(kv[1]), kv[0]))
    if flows:
        parts = [f"{', '.join(sorted({g.g.nodes[m]['name'] for m in members}))} -> {_flow_target(g, target)}"
                 for target, members in flows[:NOTE_ITEMS]]
        more = f"; and {len(flows) - NOTE_ITEMS} more" if len(flows) > NOTE_ITEMS else ""
        lines.append(f"  its fields are passed into: {'; '.join(parts)}{more}")
    if storage := _storage(g, type_id):
        lines.append(storage)
    makes = [t for m in own for _, t, d in g.g.out_edges(m, data=True) if d["kind"] == "creates" and t not in own]
    if text := _names(g, makes):
        lines.append(f"  creates: {text}")
    lines.append(f"  tests reaching it: {len(g.covering_tests(type_id))}")
    return "\n".join(lines)


def _notes_for(ctx: RunContext[Deps], type_ids) -> str:
    """Graph notes for types not noted yet in this run (each type once, to save tokens)."""
    fresh = [t for t in type_ids if t not in ctx.deps.noted]
    ctx.deps.noted.update(fresh)
    if not fresh:
        return ""
    return "Graph notes (from the dependency graph):\n" + "\n".join(graph_notes(ctx.deps.graph, t) for t in fresh)


def _hit_row(g: CodeGraph, h: Hit, hits: dict[str, Hit]) -> dict:
    row = {"depth": h.depth, "via": h.kind, **_sym(g, h.id)}
    row["path"] = " <- ".join(_label(g.g.nodes[p]) for p in g.path(h.id, hits))
    return row


def _repo_path(repo: str, path: str) -> Path | None:
    full = (REPOS_DIR / repo / path).resolve()
    return full if known_file(repo, path) else None


# ------------------------------------------------------------------ tools

def search_code(ctx: RunContext[Deps], query: str, k: int = SEARCH_K, repo: Repo | None = None) -> list[dict] | str:
    """Semantic search over code chunks in all repos (the same index Approach A uses). Returns the most similar
    chunks first, each with its symbol id, file, lines, similarity and code.

    Args:
        query: what you are looking for, in words or code terms
        k: how many chunks (at most 15)
        repo: limit to one repo
    """
    if stop := _spend(ctx, "search_code", query, k, repo):
        return stop
    hits = ctx.deps.retriever(query, max(1, min(k, MAX_SEARCH_K)), repo)
    out = []
    for h in hits:
        ctx.deps.seen_chunks.setdefault(h.chunk_id, {"id": h.chunk_id, "repo": h.repo, "file": h.file,
                                                     "lines": [h.start_line, h.end_line], "kind": h.kind,
                                                     "score": h.score})
        code = h.text if len(h.text) <= CODE_PREVIEW_CHARS else h.text[:CODE_PREVIEW_CHARS] + "\n// ... (read_file for the rest)"
        out.append({"symbol": h.symbol, "repo": h.repo, "file": h.file, "lines": f"{h.start_line}-{h.end_line}",
                    "score": h.score, "code": code})
    return out


def find_symbol(ctx: RunContext[Deps], name: str) -> dict | str:
    """Find symbols (types, methods, properties, ...) whose name or signature contains `name`. Exact names first.
    Exactly named types come with graph notes.

    Args:
        name: e.g. OrderStartedDomainEvent, Buyer.VerifyOrAddPaymentMethod, CreateOrderCommand
    """
    if stop := _spend(ctx, "find_symbol", name):
        return stop
    g = ctx.deps.graph
    found = g.find(name, limit=20)
    if not found:
        return f"No symbol contains {name!r}. Try search_code."
    key = name.split(".")[-1].lower()
    exact_types = [n for n in found if g.g.nodes[n]["kind"] in TYPE_KINDS and g.g.nodes[n]["name"].lower() == key][:2]
    out: dict = {"matches": [_sym(g, n) for n in found]}
    if notes := _notes_for(ctx, exact_types):
        out["graph_notes"] = notes
    return out


def uses(ctx: RunContext[Deps], symbol: str) -> dict | str:
    """What a symbol depends on: what it calls, creates, reads or writes, the types it uses, and what it
    implements or subscribes to. For a type, covers all its members. Use it to follow where data goes.

    Args:
        symbol: a symbol id from another tool, or a unique name
    """
    if stop := _spend(ctx, "uses", symbol):
        return stop
    g = ctx.deps.graph
    sid = _resolve(g, symbol)
    if isinstance(sid, dict):
        return sid
    own = {sid, *g.members(sid)}
    rows: dict[tuple[str, str], dict] = {}
    for src in own:
        for _, target, data in g.g.out_edges(src, data=True):
            if target in own or g.g.nodes[target].get("type") not in ("symbol", "endpoint"):
                continue
            key = (data["kind"], target)
            if key not in rows:
                rows[key] = {"edge": data["kind"], "from": _label(g.g.nodes[src]).split("(")[0], **_sym(g, target)}
    ordered = sorted(rows.values(), key=lambda r: (r["edge"], r["repo"] or "", r["name"]))
    return {"symbol": _sym(g, sid), "count": len(ordered), "uses": ordered[:MAX_LIST * 2],
            "truncated": len(ordered) > MAX_LIST * 2}


def dependents(ctx: RunContext[Deps], symbol: str, max_depth: int = 3, include_container: bool = True) -> dict | str:
    """Everything that depends on a symbol, across repos and NuGet packages: what may break if it changes.
    depth 1 references it directly. via=member_of means the code uses the symbol's containing type (it breaks
    only if the type's shape matters to it, e.g. a constructor call or serialization).

    Args:
        symbol: a symbol id from another tool, or a unique name
        max_depth: how many steps out to walk (1-5)
        include_container: also include users of the containing type
    """
    if stop := _spend(ctx, "dependents", symbol, max_depth, include_container):
        return stop
    g = ctx.deps.graph
    sid = _resolve(g, symbol)
    if isinstance(sid, dict):
        return sid
    ctx.deps.impact_checked = True
    hits = g.dependents(sid, include_container=include_container, max_depth=max(1, min(max_depth, 5)))
    rows = sorted((_hit_row(g, h, hits) for h in hits.values()), key=lambda r: (r["depth"], r["repo"] or "", r["name"]))
    return {"symbol": _sym(g, sid), "package": g.package_of(sid), "count": len(rows), "dependents": rows[:MAX_LIST],
            "truncated": len(rows) > MAX_LIST}


def covering_tests(ctx: RunContext[Deps], symbol: str) -> dict | str:
    """Test methods that reach a symbol through calls, references or HTTP endpoints, closest first, each with
    the path that connects it.

    Args:
        symbol: a symbol id from another tool, or a unique name
    """
    if stop := _spend(ctx, "covering_tests", symbol):
        return stop
    g = ctx.deps.graph
    sid = _resolve(g, symbol)
    if isinstance(sid, dict):
        return sid
    ctx.deps.impact_checked = True
    hits = g.dependents(sid)
    tests = g.covering_tests(sid)
    return {"symbol": _sym(g, sid), "count": len(tests), "tests": [_hit_row(g, h, hits) for h in tests[:MAX_LIST]],
            "truncated": len(tests) > MAX_LIST}


def package_info(ctx: RunContext[Deps], package_or_symbol: str) -> dict | str:
    """Who publishes a NuGet package and who consumes it at which version. Accepts a package id
    (eShop.Catalog.Contracts) or a symbol, in which case it reports the package that symbol ships in.

    Args:
        package_or_symbol: a package id, or a symbol id/name
    """
    if stop := _spend(ctx, "package_info", package_or_symbol):
        return stop
    g = ctx.deps.graph
    package = package_or_symbol if g.publisher_of(package_or_symbol) else None
    if package is None:
        sid = _resolve(g, package_or_symbol)
        if isinstance(sid, dict):
            return sid
        package = g.package_of(sid)
        if not package:
            return {"symbol": _sym(g, sid), "package": None,
                    "note": "This symbol's project is not packed: it is internal to its repo, so no package bump."}
    pub = g.publisher_of(package)
    consumers = g.consumers_of(package)
    return {"package": pub["package_id"], "version": pub["package_version"], "publisher_repo": pub["repo"],
            "publisher_project": pub["path"], "consumers": consumers,
            "version_pins": sorted({f"{c['repo']}/Directory.Packages.props" for c in consumers})}


def read_file(ctx: RunContext[Deps], repo: Repo, path: str, start_line: int = 1, end_line: int | None = None) -> str:
    """Read a file from a repo, with line numbers. Files of up to 250 lines come back whole; longer files in
    windows of 150-250 lines from start_line.

    Args:
        repo: catalog, ordering or contracts
        path: repo-relative path, e.g. src/Ordering.Domain/AggregatesModel/BuyerAggregate/Buyer.cs
        start_line: first line to return (1-based)
        end_line: last line to return
    """
    if stop := _spend(ctx, "read_file", repo, path, start_line, end_line):
        return stop
    full = _repo_path(repo, path)
    if full is None:
        return f"No file {path!r} in repo {repo!r}. Use list_files or a path from another tool."
    try:
        lines = full.read_text(encoding="utf-8-sig").splitlines()
    except UnicodeDecodeError:
        return f"{path} is not a text file."
    if len(lines) <= MAX_READ_LINES:
        start, end = 1, len(lines)
    else:
        start = max(1, min(start_line, len(lines)))
        end = max(end_line or len(lines), start + MIN_READ_LINES - 1)
        end = min(len(lines), end, start + MAX_READ_LINES - 1)
    body = "\n".join(f"{i:>4}  {lines[i - 1]}" for i in range(start, end + 1))
    more = f"\n... {len(lines) - end} more lines (read_file with start_line={end + 1})" if end < len(lines) else ""
    g = ctx.deps.graph
    types = sorted((n for n, a in g.g.nodes(data=True)
                    if a.get("type") == "symbol" and a["kind"] in TYPE_KINDS and a["repo"] == repo
                    and a["file"] == path),
                   key=lambda n: g.g.nodes[n]["start_line"])
    notes = _notes_for(ctx, types)
    return f"{repo}/{path} (lines {start}-{end} of {len(lines)})\n{body}{more}" + (f"\n\n{notes}" if notes else "")


def list_files(ctx: RunContext[Deps], repo: Repo, contains: str = "") -> dict | str:
    """List a repo's files whose path contains some text (case-insensitive), e.g. "Migrations",
    "Directory.Packages.props", "EntityConfigurations", ".csproj". Build output folders are skipped.

    Args:
        repo: catalog, ordering or contracts
        contains: text the path must contain; empty lists everything
    """
    if stop := _spend(ctx, "list_files", repo, contains):
        return stop
    root = REPOS_DIR / repo
    needle = contains.lower()
    found = sorted(str(p.relative_to(root)) for p in root.rglob("*")
                   if p.is_file() and not SKIP_DIRS.intersection(p.relative_to(root).parts[:-1])
                   and needle in str(p.relative_to(root)).lower())
    return {"repo": repo, "count": len(found), "files": found[:MAX_LIST * 2], "truncated": len(found) > MAX_LIST * 2}


TOOLS = [search_code, find_symbol, uses, dependents, covering_tests, package_info, read_file, list_files]


# ------------------------------------------------------------------ run

IMPACT_REMINDER = ("Before answering, run dependents and covering_tests on the symbols you plan to change, so "
                   "breakpoints and covering tests come from the dependency graph rather than from guesses.")


def check_impact_was_traced(ctx: RunContext[Deps], plan: ImpactPlan) -> ImpactPlan:
    """Output validator: an answer with no graph-based impact check is sent back once, while budget remains."""
    d = ctx.deps
    if not d.impact_checked and not d.reminded and d.calls < d.max_tool_calls:
        d.reminded = True
        raise ModelRetry(IMPACT_REMINDER)
    return plan


def check_answer(ctx: RunContext[Deps], plan: ImpactPlan) -> ImpactPlan:
    """Output validator: the answer checks A gets too (paths, package bumps)."""
    return ctx.deps.checks(plan) if ctx.deps.checks else plan


def build_agent(model: Model | str, doc: dict, max_tool_calls: int) -> Agent[Deps, ImpactPlan]:
    agent = Agent(model, output_type=ImpactPlan, deps_type=Deps, tools=TOOLS,
                  instructions=BASE_INSTRUCTIONS + "\n" + system_overview(doc) + "\n"
                  + AGENT_INSTRUCTIONS.format(max_tool_calls=max_tool_calls),
                  model_settings={"temperature": 0}, retries=OUTPUT_RETRIES)
    agent.output_validator(check_impact_was_traced)
    agent.output_validator(check_answer)
    return agent


def tool_log(messages) -> list[dict]:
    """Every tool call in order, with its arguments and what it returned (trimmed), for the record and the UI."""
    returns = {}
    for m in messages:
        for p in getattr(m, "parts", []):
            if isinstance(p, ToolReturnPart):
                returns[p.tool_call_id] = p.model_response_str()
    log = []
    for m in messages:
        if not isinstance(m, ModelResponse):
            continue
        for p in m.parts:
            if isinstance(p, ToolCallPart) and p.tool_name in {t.__name__ for t in TOOLS}:
                result = returns.get(p.tool_call_id, "")
                log.append({"tool": p.tool_name, "args": p.args_as_dict(), "result_chars": len(result),
                            "result": result[:4000]})
    return log


def run(request: str, model: Model | str | None = None, max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS,
        retriever: Callable[[str, int, str | None], list[SearchHit]] | None = None,
        graph: CodeGraph | None = None, save: bool = True, case_id: str | None = None) -> RunRecord:
    settings = get_settings()
    model = model or f"openai:{settings.agent_model}"
    doc = json.loads(CODEGRAPH_JSON.read_text())
    graph = graph or CodeGraph(doc)
    retriever = retriever or (lambda q, n, repo: search(q, k=n, repo=repo, settings=settings))
    deps = Deps(graph=graph, retriever=retriever, max_tool_calls=max_tool_calls, checks=AnswerChecks(doc, graph))
    agent = build_agent(model, doc, max_tool_calls)

    started = datetime.now(timezone.utc)
    t0 = time.perf_counter()
    record = RunRecord(
        approach="agent", request=request, model=model if isinstance(model, str) else model.model_name, k=None,
        started_at=started.isoformat(timespec="seconds"), latency_s=0.0, input_tokens=0, output_tokens=0,
        requests=0, tool_calls=0, retrieved=[], plan=None, case_id=case_id)
    # The soft budget in _spend asks the model to stop; these hard limits only catch a model that ignores it.
    limits = UsageLimits(tool_calls_limit=max_tool_calls + 10, request_limit=max_tool_calls + 15)
    with capture_run_messages() as messages:
        try:
            result = agent.run_sync(wrap_request(request), deps=deps, usage_limits=limits)
            record.plan = result.output.model_dump()
            record.unknown_files = check_paths(result.output)
            usage = result.usage
            record.input_tokens, record.output_tokens, record.requests = usage.input_tokens, usage.output_tokens, usage.requests
        except Exception as e:  # noqa: BLE001 - recorded for failure analysis
            record.error = f"{type(e).__name__}: {e}"
    record.checks_sent = deps.checks.sent
    record.tool_log = tool_log(messages)
    record.tool_calls = len(record.tool_log)
    record.retrieved = list(deps.seen_chunks.values())
    record.latency_s = round(time.perf_counter() - t0, 2)
    if save:
        runs.save(record, started)
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("request", help="the change request, in plain language")
    parser.add_argument("--max-tool-calls", type=int, default=DEFAULT_MAX_TOOL_CALLS)
    parser.add_argument("--case", help="the eval case this run is scored against (evals/cases/<id>)")
    args = parser.parse_args()
    record = run(args.request, max_tool_calls=args.max_tool_calls, case_id=args.case)
    print("\nTool calls:")
    for i, c in enumerate(record.tool_log, 1):
        print(f"  {i:>2}. {c['tool']}({', '.join(f'{k}={v!r}' for k, v in c['args'].items())})  -> {c['result_chars']} chars")
    print_record(record)


if __name__ == "__main__":
    main()
