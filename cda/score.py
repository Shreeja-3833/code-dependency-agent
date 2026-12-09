"""Scoring: compare saved runs of A and B (data/runs/) with the sandbox's answer key (data/sandbox/results/).

    evals/cases/<id>/case.json            one eval case
    sandbox result, phase full            must have passed; its changed files are the key for files_to_change
    sandbox result, phase core            its compile errors and failing tests are the key for breakpoints

A run belongs to a case through its `case_id` (set with --case, from the Runs tab, or linked later with
`link`). Runs without one fall back to an exact match of the request text with the case's request.

Files: precision and recall of files_to_change against every file the reference change touched, and again
for code files only (without the release files: the publisher's .csproj and the consumers'
Directory.Packages.props, which the release step edits).

Breakpoints: a predicted breakpoint is a hit when it names, in the same repo, a file that failed to compile,
or a failing test (as Class.Method in its symbol, or the file that holds that test's class). Predictions in a
test project that could not be built in the core phase cannot be checked: they are counted as unverifiable,
not as misses. Runtime breakpoints that no test catches are invisible to the sandbox, so they count as extra.

Usage:  .venv/bin/python -m cda.score [--case rename-orderid] [--no-save]
        .venv/bin/python -m cda.score link <run file name> <case id>     (or `-` to unlink)
"""
from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean

from cda import runs, sandbox
from cda.config import ROOT
from cda.prompts import REPOS_DIR
from cda.sandbox import load_case

CASES_DIR = ROOT / "evals" / "cases"
SCORES_DIR = ROOT / "data" / "scores"
CASE_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")

FileKey = tuple[str, str]          # (repo, repo-relative path)


def normalize_request(text: str) -> str:
    return " ".join(text.split()).lower()


def norm_path(path: str) -> str:
    path = path.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def method_of(symbol: str) -> str:
    """'eShop.X.ContractSurfaceTests.Public_surface(string)' -> 'ContractSurfaceTests.Public_surface'."""
    return ".".join(symbol.split("(")[0].strip().split(".")[-2:])


def case_dir(case_id: str, cases_dir: Path | None = None) -> Path:
    """The folder of an existing case; ValueError for anything else (the id comes from the page or the CLI)."""
    cases_dir = cases_dir or CASES_DIR
    if not isinstance(case_id, str) or not CASE_ID.match(case_id) or not (cases_dir / case_id / "case.json").is_file():
        raise ValueError(f"no such case: {case_id!r}")
    return cases_dir / case_id


def list_cases(cases_dir: Path | None = None) -> list[dict]:
    cases_dir = cases_dir or CASES_DIR
    out = []
    for path in sorted(cases_dir.glob("*/case.json")):
        try:
            meta = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        out.append({"id": path.parent.name, "request": meta.get("request", ""), "releases": meta.get("releases", {}),
                    "split": meta.get("split"), "kind": meta.get("kind"),
                    "notes": meta.get("notes", ""),
                    "core": sorted(p.stem for p in (path.parent / "core").glob("*.patch")),
                    "fix": sorted(p.stem for p in (path.parent / "fix").glob("*.patch"))})
    return out


# ------------------------------------------------------------------ the key

@dataclass
class Key:
    case: str
    request: str
    changed_files: set[FileKey]
    release_files: set[FileKey]
    breakpoints: list[dict]            # kind, repo, file, and test (Class.Method) for failing tests
    not_built: set[FileKey]            # (repo, test project) that could not be built in the core phase
    core_result: str
    full_result: str
    packages: set[str] = field(default_factory=set)   # packages the reference change releases (bumped)

    def describe(self) -> dict:
        """The key as the page shows it."""
        return {"case": self.case, "request": self.request, "core": self.core_result, "full": self.full_result,
                "breakpoints": [{**b, "label": truth_label(b)} for b in self.breakpoints],
                "changed_files": [{"repo": r, "file": f, "release": (r, f) in self.release_files}
                                  for r, f in sorted(self.changed_files)],
                "not_built": sorted(f"{r}/{p}" for r, p in self.not_built)}


def truth_label(t: dict) -> str:
    return f"{t['repo']}/{t['test']} (failing test)" if t["kind"] == "test" else f"{t['repo']}/{t['file']} (compile error)"


def latest_result(case_id: str, phase: str, results_dir: Path) -> Path | None:
    """Result files are named <UTC time, 15 chars>-<case>-<phase>.json; the newest one wins."""
    found = sorted(p for p in results_dir.glob(f"*-{case_id}-{phase}.json") if p.name[16:] == f"{case_id}-{phase}.json")
    return found[-1] if found else None


def test_file(repo: str, test_class: str, repos_dir: Path) -> str | None:
    """The file that declares a test class, so a prediction can name the test by its file."""
    pattern = re.compile(rf"\bclass\s+{re.escape(test_class)}\b")
    for path in sorted((repos_dir / repo / "tests").rglob("*.cs")):
        if {"bin", "obj"} & set(path.parts):
            continue
        if pattern.search(path.read_text(encoding="utf-8-sig", errors="replace")):
            return path.relative_to(repos_dir / repo).as_posix()
    return None


def load_key(case_path: Path, results_dir: Path | None = None, repos_dir: Path = REPOS_DIR) -> Key:
    """The answer key for one case. Raises ValueError when the sandbox has not produced a usable one."""
    results_dir = results_dir or sandbox.RESULTS_DIR
    case = load_case(case_path)
    core_path, full_path = latest_result(case.id, "core", results_dir), latest_result(case.id, "full", results_dir)
    if not core_path or not full_path:
        raise ValueError(f"{case.id}: no sandbox result for both phases yet; run the sandbox on this case")
    core, full = json.loads(core_path.read_text()), json.loads(full_path.read_text())
    if not full["passed"]:
        raise ValueError(f"{case.id}: the full phase did not pass ({full_path.name}), so the reference change is wrong")
    if core["error"]:
        raise ValueError(f"{case.id}: the core phase stopped with an error ({core_path.name}): {core['error']}")

    release_files = set()
    for rel in full["releases"]:
        release_files.add((rel["publisher_repo"], rel["project"]))
        release_files |= {(repo, "Directory.Packages.props") for repo in rel["consumers"]}
    breakpoints = []
    for b in core["breakpoints"]:
        if b["kind"] == "compile":
            breakpoints.append({"kind": "compile", "repo": b["repo"], "file": b["file"]})
        else:
            breakpoints.append({"kind": "test", "repo": b["repo"], "test": b["test"],
                                "file": test_file(b["repo"], b["test"].split(".")[0], repos_dir)})
    return Key(case=case.id, request=case.request,
               changed_files={tuple(f.split("/", 1)) for f in full["changed_files"]},
               release_files=release_files, breakpoints=breakpoints,
               not_built={(p["repo"], p["project"]) for p in core["test_projects"] if p["status"] == "not_built"},
               core_result=core_path.name, full_result=full_path.name,
               packages={rel["package"] for rel in full["releases"]})


# ------------------------------------------------------------------ scoring one run

def ratio(hits: int, total: int) -> float | None:
    return round(hits / total, 3) if total else None


def accuracy(correct: int, extra: int, missed: int) -> float:
    """correct / (correct + extra + missed): the share of everything either side named that both agree on
    (Jaccard). 1.0 only for an exact match; an empty prediction of an empty key is exact too."""
    total = correct + extra + missed
    return round(correct / total, 3) if total else 1.0


def score_files(predicted: set[FileKey], truth: set[FileKey]) -> dict:
    hits = predicted & truth
    return {"precision": ratio(len(hits), len(predicted)), "recall": ratio(len(hits), len(truth)),
            "accuracy": accuracy(len(hits), len(predicted - truth), len(truth - predicted)),
            "hits": sorted("/".join(f) for f in hits), "missed": sorted("/".join(f) for f in truth - predicted),
            "extra": sorted("/".join(f) for f in predicted - truth)}


def matches(pred: dict, truth: dict) -> bool:
    if pred["repo"] != truth["repo"]:
        return False
    if truth.get("file") and norm_path(pred["file"]) == truth["file"]:
        return True
    return truth["kind"] == "test" and method_of(pred["symbol"]) == truth["test"]


def score_breakpoints(predicted: list[dict], key: Key) -> dict:
    """Each prediction comes back as a dict (repo, file, symbol, kind, reason, label) in hits, extra or
    unverifiable; hits also name the real breakpoints they match. missed: labels of real breakpoints."""
    hits, extra, unverifiable, found = [], [], [], set()
    for p in predicted:
        item = {"repo": p["repo"], "file": norm_path(p["file"]), "symbol": p["symbol"], "kind": p["kind"],
                "reason": p.get("reason", "")}
        item["label"] = f"{item['repo']}/{item['file']} {item['symbol']} ({item['kind']})"
        matched = [i for i, t in enumerate(key.breakpoints) if matches(p, t)]
        if matched:
            item["matches"] = [truth_label(key.breakpoints[i]) for i in matched]
            hits.append(item)
            found.update(matched)
            continue
        parts = item["file"].split("/")
        if len(parts) > 2 and parts[0] == "tests" and (p["repo"], parts[1]) in key.not_built:
            unverifiable.append(item)
        else:
            extra.append(item)
    checked = len(hits) + len(extra)
    missed = [truth_label(t) for i, t in enumerate(key.breakpoints) if i not in found]
    return {"precision": ratio(len(hits), checked), "recall": ratio(len(found), len(key.breakpoints)),
            "accuracy": accuracy(len(found), len(extra), len(missed)),
            "found": len(found), "real": len(key.breakpoints),
            "hits": hits, "missed": missed, "extra": extra, "unverifiable": unverifiable}


def describe_run(row: dict) -> list[str]:
    """A few plain sentences on what the run got right, what it missed and what it got wrong."""
    if row["breakpoints"] is None:
        return [f"The run produced no plan ({row['error'] or 'no output'}), so there is nothing to score."]
    b, f, c = row["breakpoints"], row["files"], row["code_files"]
    out = []
    names = lambda items: ", ".join(i["symbol"] for i in items)
    if b["real"]:
        line = f"Breakpoints: found {b['found']} of the {b['real']} that really break"
        out.append(line + (f" ({names(b['hits'])})." if b["hits"] else "."))
    else:
        out.append("Breakpoints: nothing breaks in the sandbox for this change.")
    if b["missed"]:
        out.append(f"Missed: {'; '.join(b['missed'])}.")
    if b["extra"]:
        out.append(f"Flagged {len(b['extra'])} that did not break: {names(b['extra'])}.")
    if b["unverifiable"]:
        out.append(f"{len(b['unverifiable'])} could not be checked, because their test project did not build "
                   f"after the change: {names(b['unverifiable'])}.")
    total = len(f["hits"]) + len(f["missed"])
    out.append(f"Files: named {len(f['hits'])} of the {total} files the reference change touches"
               f" ({len(c['hits'])} of {len(c['hits']) + len(c['missed'])} code files).")
    if c["missed"]:
        out.append(f"Missing code files: {', '.join(c['missed'])}.")
    if f["extra"]:
        out.append(f"Named {len(f['extra'])} that the reference change does not touch: {', '.join(f['extra'])}.")
    return out


def overall(row: dict) -> float:
    """One number per run: the mean of breakpoint accuracy and code-file accuracy (release files are left
    out because the workflow's package bumps are mechanical)."""
    return round((row["breakpoints"]["accuracy"] + row["code_files"]["accuracy"]) / 2, 3)


def score_run(run: dict, key: Key, run_name: str = "", matched_by: str = "case") -> dict:
    row = {"run": run_name, "case": key.case, "matched_by": matched_by, "request": run["request"],
           "approach": run["approach"], "model": run["model"], "variant": run.get("variant"), "started_at": run.get("started_at"),
           "latency_s": run["latency_s"], "input_tokens": run["input_tokens"], "output_tokens": run["output_tokens"],
           "tool_calls": run["tool_calls"], "unknown_files": len(run.get("unknown_files") or []), "error": run.get("error")}
    plan = run.get("plan")
    if not plan:
        row.update(files=None, code_files=None, breakpoints=None, bumps=None, accuracy=None)
    else:
        predicted = {(f["repo"], norm_path(f["file"])) for f in plan["files_to_change"]}
        row.update(files=score_files(predicted, key.changed_files),
                   code_files=score_files(predicted - key.release_files, key.changed_files - key.release_files),
                   breakpoints=score_breakpoints(plan["breakpoints"], key))
        bumped = {b["package"] for s in plan["workflow"] for b in s.get("package_bumps", [])}
        row["bumps"] = {"exact": bumped == key.packages, "extra": sorted(bumped - key.packages),
                        "missed": sorted(key.packages - bumped)}
        row["accuracy"] = overall(row)
    row["summary"] = describe_run(row)
    return row


# ------------------------------------------------------------------ all runs

@dataclass
class Report:
    keys: dict[str, dict] = field(default_factory=dict)     # case -> the key, as the page shows it
    skipped: dict[str, str] = field(default_factory=dict)   # case -> why it has no key
    rows: list[dict] = field(default_factory=list)
    summary: list[dict] = field(default_factory=list)
    unlinked: list[dict] = field(default_factory=list)      # runs that belong to no case


def summarize(rows: list[dict]) -> list[dict]:
    """Mean per case, approach, model and variant over its runs (runs without a plan count only in `failed`)."""
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        groups.setdefault((r["case"], r["approach"], r["model"], r.get("variant") or ""), []).append(r)
    out = []
    for (case, approach, model, variant), rs in sorted(groups.items()):
        ok = [r for r in rs if r["breakpoints"] is not None]

        def avg(part: str, metric: str) -> float | None:
            values = [r[part][metric] for r in ok if r[part][metric] is not None]
            return round(mean(values), 3) if values else None

        out.append({"case": case, "approach": approach, "model": model, "variant": variant or None,
                    "runs": len(rs), "failed": len(rs) - len(ok),
                    "files_precision": avg("files", "precision"), "files_recall": avg("files", "recall"),
                    "code_files_precision": avg("code_files", "precision"), "code_files_recall": avg("code_files", "recall"),
                    "breakpoints_precision": avg("breakpoints", "precision"),
                    "breakpoints_recall": avg("breakpoints", "recall"),
                    "breakpoints_accuracy": avg("breakpoints", "accuracy"),
                    "code_files_accuracy": avg("code_files", "accuracy"),
                    "accuracy": round(mean(r["accuracy"] for r in ok), 3) if ok else None,
                    "bumps_exact": round(mean(r["bumps"]["exact"] for r in ok), 3) if ok else None,
                    "latency_s": round(mean(r["latency_s"] for r in rs), 1),
                    "input_tokens": round(mean(r["input_tokens"] for r in rs))})
    return out


def score_all(cases_dir: Path | None = None, runs_dir: Path | None = None, results_dir: Path | None = None,
              repos_dir: Path = REPOS_DIR, only: str | None = None) -> Report:
    cases_dir, runs_dir = cases_dir or CASES_DIR, runs_dir or runs.RUNS_DIR
    report = Report()
    known = {c["id"] for c in list_cases(cases_dir)}
    keys: dict[str, Key] = {}
    for case_id in sorted(known):
        if only and case_id != only:
            continue
        try:
            keys[case_id] = load_key(cases_dir / case_id, results_dir, repos_dir)
        except ValueError as e:
            report.skipped[case_id] = str(e)
            continue
        report.keys[case_id] = keys[case_id].describe()
    by_request = {normalize_request(k.request): k for k in keys.values()}
    requests_of_known = {normalize_request(c["request"]) for c in list_cases(cases_dir)}
    for path in sorted(runs_dir.glob("*.json")) if runs_dir.exists() else []:
        try:
            run = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if run.get("approach") not in ("rag", "agent"):
            continue
        case_id = run.get("case_id")
        if case_id in keys:
            report.rows.append(score_run(run, keys[case_id], path.name, "case"))
        elif case_id in known:
            continue                    # linked, but that case has no key (yet) or was filtered out
        elif normalize_request(run["request"]) in by_request:
            report.rows.append(score_run(run, by_request[normalize_request(run["request"])], path.name, "request"))
        elif normalize_request(run["request"]) not in requests_of_known and not only:
            report.unlinked.append({"run": path.name, "request": run["request"], "approach": run["approach"],
                                    "model": run["model"], "started_at": run.get("started_at"),
                                    "case_id": case_id})
    report.summary = summarize(report.rows)
    return report


def fmt(value: float | None) -> str:
    return "  -  " if value is None else f"{value:.2f}"


def print_report(report: Report) -> None:
    for case, why in report.skipped.items():
        print(f"skipped {case}: {why}")
    if not report.rows:
        print("No saved runs belong to a case with an answer key.")
    else:
        print(f"\n{'run':<44} {'files P/R':>11} {'code P/R':>11} {'breaks P/R':>11} {'acc':>5}")
        for r in report.rows:
            if r["breakpoints"] is None:
                print(f"{r['run'][:44]:<44}  no plan: {r['error']}")
                continue
            f, c, b = r["files"], r["code_files"], r["breakpoints"]
            print(f"{r['run'][:44]:<44} {fmt(f['precision'])}/{fmt(f['recall'])} {fmt(c['precision'])}/{fmt(c['recall'])} "
                  f"{fmt(b['precision'])}/{fmt(b['recall'])} {fmt(r['accuracy'])}")
            for line in r["summary"]:
                print(f"    {line}")
        print(f"\n{'case':<22} {'approach':<6} {'model':<20} {'runs':>4} {'files P/R':>11} {'code P/R':>11} {'breaks P/R':>11} {'acc':>5} {'latency':>8} {'tokens in':>10}")
        for s in report.summary:
            print(f"{s['case'][:22]:<22} {s['approach']:<6} {s['model'][:20]:<20} {s['runs']:>4} "
                  f"{fmt(s['files_precision'])}/{fmt(s['files_recall'])} {fmt(s['code_files_precision'])}/{fmt(s['code_files_recall'])} "
                  f"{fmt(s['breakpoints_precision'])}/{fmt(s['breakpoints_recall'])} {fmt(s['accuracy'])} {s['latency_s']:>7}s {s['input_tokens']:>10}")
    if report.unlinked:
        print(f"\n{len(report.unlinked)} run(s) belong to no case; link one with `python -m cda.score link <run> <case>`:")
        for u in report.unlinked:
            print(f"  {u['run']}  {u['request'][:80]!r}")


def link(run_name: str, case_id: str | None, cases_dir: Path | None = None) -> dict:
    """Links a saved run to a case (None unlinks it). Returns the updated record."""
    if case_id is not None:
        case_dir(case_id, cases_dir)
    return runs.link_case(run_name, case_id)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command")
    linker = sub.add_parser("link", help="link a saved run to a case")
    linker.add_argument("run", help="file name in data/runs")
    linker.add_argument("case_id", metavar="case", help="case id, or - to unlink")
    parser.add_argument("--case", help="score only this case id")
    parser.add_argument("--no-save", action="store_true", help="do not write data/scores/<UTC time>.json")
    args = parser.parse_args()
    if args.command == "link":
        record = link(args.run, None if args.case_id == "-" else args.case_id)
        print(f"{args.run}: case_id = {record['case_id']}")
        return
    report = score_all(only=args.case)
    print_report(report)
    if not args.no_save and report.rows:
        SCORES_DIR.mkdir(parents=True, exist_ok=True)
        path = SCORES_DIR / f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}.json"
        path.write_text(json.dumps(report.__dict__, indent=2))
        print(f"\nsaved: {path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
