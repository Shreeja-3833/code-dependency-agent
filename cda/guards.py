"""Answer checks shared by A and B: code checks the ImpactPlan before it is accepted (DECISIONS.md D-35).

    plan --> checks --> problems? --> sent back once per check, with the reason --> corrected plan (or the same one)

1. Paths: every file named must exist in the repos, unless the plan marks it as a new file (`new_file`).
   Breakpoints must name existing files: a file that does not exist yet cannot break.
2. Package bumps: a bump of a package is justified only by a changed file inside the project that publishes it,
   and a changed file inside such a project needs a bump of its package (the release flow in BASE_INSTRUCTIONS).
   Only eShop.Catalog.Contracts and eShop.Ordering.Contracts are published by these repos; the shared eShop.*
   infrastructure packages are fixed at 1.0.0 (D-5).

B only, given the dependency graph (D-36): the graph is how B finds code, so these are B's and not A's.
3. Missed impact: files that directly use a symbol the plan says it changes (a name from a change sentence,
   declared in that file), in a way the change can break, and that the plan does not name. A type is followed
   to the code that constructs it; a member to the code that calls or reads it; a rename, removal or deletion to
   every reference. The plan is told each of these files needs a change or breaks, and decides which.
4. Unsupported breakpoints: a breakpoint in a file that no dependency path connects to the files the plan changes.

Each check sends the plan back at most once per run; problems found at the same time go back in one message.
A plan that still fails after its retry is accepted as it is (and scored as it is): the checks never edit a plan.
Checks 1 and 2 use only the plan and the project list both approaches already see in the system overview, so
they are the same for A and B (AGENTS.md: nothing may help one approach and not the other).
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath

from pydantic_ai import ModelRetry

from cda.graph import DEPENDENCY_KINDS, CodeGraph
from cda.prompts import known_file
from cda.schema import ImpactPlan

# Output retries an approach allows: one per check here, plus B's impact reminder.
OUTPUT_RETRIES = 5
MAX_SUGGESTED_FILES = 8
TYPE_KINDS = {"class", "record", "interface", "enum"}
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
RENAME = re.compile(r"\b(renam|remov|delet)", re.IGNORECASE)


class AnswerChecks:
    def __init__(self, doc: dict, graph: CodeGraph | None = None):
        # package id -> (publishing repo, project folder), e.g. eShop.Catalog.Contracts -> (catalog, src/Catalog.Contracts)
        self.packages = {p["package_id"]: (p["repo"], str(PurePosixPath(p["path"]).parent))
                         for p in doc["projects"] if p.get("package_id")}
        self.graph = graph                 # B only: enables checks 3 and 4
        self.sent: list[str] = []        # every message sent back, for the run record
        self._done: set[str] = set()     # checks that already sent the plan back

    # ---------------------------------------------------------------- the checks

    def path_problems(self, plan: ImpactPlan) -> list[str]:
        new = {(f.repo, f.file) for f in plan.files_to_change if f.new_file}
        out = []
        for f in plan.files_to_change:
            if not f.new_file and not known_file(f.repo, f.file):
                out.append(f"files_to_change: {f.repo}/{f.file} does not exist. Name an existing file, or set "
                           f"new_file to true if this change creates it (name a file, not a folder).")
        for s in plan.workflow:
            for file in s.files:
                if (s.repo, file) not in new and not known_file(s.repo, file):
                    out.append(f"workflow step {s.order}: {s.repo}/{file} does not exist and is not a new file in files_to_change.")
        for b in plan.breakpoints:
            if not known_file(b.repo, b.file):
                out.append(f"breakpoint {b.symbol}: {b.repo}/{b.file} does not exist; a breakpoint must be an existing "
                           f"file that stops compiling or holds a failing test.")
        return out

    def bump_problems(self, plan: ImpactPlan) -> list[str]:
        changed = {(f.repo, f.file) for f in plan.files_to_change if not f.file.endswith((".csproj", ".props"))}

        def in_project(package: str) -> list[str]:
            repo, folder = self.packages[package]
            return sorted(file for r, file in changed if r == repo and file.startswith(folder + "/"))

        bumped = {b.package for s in plan.workflow for b in s.package_bumps}
        out = []
        for package in sorted(bumped):
            if package not in self.packages:
                out.append(f"{package} is not published by any of the three repos (only "
                           f"{', '.join(sorted(self.packages))} are; shared eShop.* packages stay at 1.0.0): remove that bump.")
            elif not in_project(package):
                repo, folder = self.packages[package]
                out.append(f"{package} is bumped, but no file in its project ({repo}/{folder}) is in files_to_change. "
                           f"Remove the bump, or add the contract file that changes.")
        for package in sorted(self.packages):
            if package not in bumped and (files := in_project(package)):
                out.append(f"{', '.join(files)} ships in the {package} package, which is not bumped: add the release "
                           f"steps (bump <Version> and publish, then bump the version in each consumer's "
                           f"Directory.Packages.props) to the workflow's package_bumps.")
        return out

    def changed_symbols(self, plan: ImpactPlan) -> dict[str, bool]:
        """Symbols the plan says it changes -> whether it renames or removes them. A symbol counts when its name is
        in the change sentence of the file that declares it."""
        out: dict[str, bool] = {}
        for f in plan.files_to_change:
            if f.new_file:
                continue
            words, renamed = set(IDENT.findall(f.change)), bool(RENAME.search(f.change))
            for node in self.graph.symbols_in_file(f.repo, f.file):
                if self.graph.symbol(node)["name"] in words:
                    out[node] = out.get(node, False) or renamed
        return out

    def missed_impact(self, plan: ImpactPlan) -> dict[tuple[str, str], tuple[str, str]]:
        """Files that directly use a changed symbol in a way the change can break -> (symbol used, edge kind)."""
        g = self.graph
        named = {(f.repo, f.file) for f in plan.files_to_change} | {(b.repo, b.file) for b in plan.breakpoints}
        found: dict[tuple[str, str], tuple[str, str]] = {}
        for node, renamed in self.changed_symbols(plan).items():
            is_type = g.symbol(node)["kind"] in TYPE_KINDS
            targets = [node] + ([m for m in g.members(node) if g.symbol(m)["kind"] == "constructor"] if is_type else [])
            for target in targets:
                for src, _, kind in g.g.in_edges(target, data="kind"):
                    if renamed:
                        breaks = kind in DEPENDENCY_KINDS
                    else:
                        breaks = kind == "creates" if is_type else kind in {"calls", "creates", "accesses"}
                    where = g.file_of(src)
                    if breaks and where and where not in named and where not in found:
                        found[where] = (g.symbol(node)["display"], kind)
        return found

    def unsupported_breakpoints(self, plan: ImpactPlan) -> list[str]:
        """Breakpoints in files no dependency path connects to the files the plan changes."""
        g = self.graph
        changed = {(f.repo, f.file) for f in plan.files_to_change if not f.new_file}
        starts = [n for repo, file in changed for n in g.symbols_in_file(repo, file)]
        reached = {g.file_of(n) for n in g.dependents(starts)} | changed
        return [f"breakpoint {b.symbol} ({b.repo}/{b.file}): no dependency in the code graph leads from the files you "
                f"change to this file. Remove it, or give the concrete link in its reason."
                for b in plan.breakpoints if (b.repo, b.file) not in reached]

    def impact_problems(self, plan: ImpactPlan) -> list[str]:
        missed = list(self.missed_impact(plan).items())[:MAX_SUGGESTED_FILES]
        if not missed:
            return []
        lines = [f"{repo}/{file} uses {symbol} ({kind})" for (repo, file), (symbol, kind) in missed]
        return ["These files use code your plan changes but are not in the plan: "
                + "; ".join(lines) + ". For each one, decide: it needs a change (add it to files_to_change), it stops "
                "compiling or a test in it fails (add it as a breakpoint), or your change does not affect it (leave it "
                "out). Read it if you are not sure."]

    # ---------------------------------------------------------------- the validator

    def __call__(self, plan: ImpactPlan) -> ImpactPlan:
        found = {"paths": self.path_problems(plan), "bumps": self.bump_problems(plan)}
        if self.graph is not None:
            found |= {"impact": self.impact_problems(plan), "unsupported": self.unsupported_breakpoints(plan)}
        new = {name: problems for name, problems in found.items() if problems and name not in self._done}
        if not new:
            return plan
        self._done |= new.keys()
        message = ("Your ImpactPlan has problems. Fix them and return the whole plan again; if one is not a problem, "
                   "say why in assumptions.\n" + "\n".join(f"- {p}" for problems in new.values() for p in problems))
        self.sent.append(message)
        raise ModelRetry(message)
