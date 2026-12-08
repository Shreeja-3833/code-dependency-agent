"""Scoring: compare saved runs of A and B (data/runs/) with the sandbox's answer key (data/sandbox/results/).

    evals/cases/<id>/case.json            the request; runs are matched to a case by its exact text
    sandbox result, phase full            must have passed; its changed files are the key for files_to_change
    sandbox result, phase core            its compile errors and failing tests are the key for breakpoints

Files: precision and recall of files_to_change against every file the reference change touched, and again
for code files only (without the release files: the publisher's .csproj and the consumers'
Directory.Packages.props, which the release step edits).

Breakpoints: a predicted breakpoint is a hit when it names, in the same repo, a file that failed to compile,
or a failing test (as Class.Method in its symbol, or the file that holds that test's class). Predictions in a
test project that could not be built in the core phase cannot be checked: they are counted as unverifiable,
not as misses. Runtime breakpoints that no test catches are invisible to the sandbox, so they count as extra.

Usage:  .venv/bin/python -m cda.score [--case rename-orderid] [--no-save]
"""
from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean

from cda.config import ROOT
from cda.prompts import REPOS_DIR
from cda.runs import RUNS_DIR
from cda.sandbox import RESULTS_DIR, load_case

CASES_DIR = ROOT / "evals" / "cases"
SCORES_DIR = ROOT / "data" / "scores"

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


def load_key(case_dir: Path, results_dir: Path = RESULTS_DIR, repos_dir: Path = REPOS_DIR) -> Key:
    """The answer key for one case. Raises ValueError when the sandbox has not produced a usable one."""
    case = load_case(case_dir)
    core_path, full_path = latest_result(case.id, "core", results_dir), latest_result(case.id, "full", results_dir)
    if not core_path or not full_path:
        raise ValueError(f"{case.id}: no sandbox result yet; run `python -m cda.sandbox run {case_dir}`")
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
               core_result=core_path.name, full_result=full_path.name)


# ------------------------------------------------------------------ scoring one run

def ratio(hits: int, total: int) -> float | None:
    return round(hits / total, 3) if total else None


def score_files(predicted: set[FileKey], truth: set[FileKey]) -> dict:
    hits = predicted & truth
    return {"precision": ratio(len(hits), len(predicted)), "recall": ratio(len(hits), len(truth)),
            "hits": sorted("/".join(f) for f in hits), "missed": sorted("/".join(f) for f in truth - predicted),
            "extra": sorted("/".join(f) for f in predicted - truth)}


def matches(pred: dict, truth: dict) -> bool:
    if pred["repo"] != truth["repo"]:
        return False
    if truth.get("file") and norm_path(pred["file"]) == truth["file"]:
        return True
    return truth["kind"] == "test" and method_of(pred["symbol"]) == truth["test"]


def score_breakpoints(predicted: list[dict], key: Key) -> dict:
    hits, extra, unverifiable, found = [], [], [], set()
    for p in predicted:
        label = f"{p['repo']}/{norm_path(p['file'])} {p['symbol']} ({p['kind']})"
        matched = [i for i, t in enumerate(key.breakpoints) if matches(p, t)]
        if matched:
            hits.append(label)
            found.update(matched)
            continue
        parts = norm_path(p["file"]).split("/")
        if len(parts) > 2 and parts[0] == "tests" and (p["repo"], parts[1]) in key.not_built:
            unverifiable.append(label)
        else:
            extra.append(label)
    checked = len(hits) + len(extra)
    missed = [f"{t['repo']}/{t.get('test') or t['file']} ({t['kind']})" for i, t in enumerate(key.breakpoints) if i not in found]
    return {"precision": ratio(len(hits), checked), "recall": ratio(len(found), len(key.breakpoints)),
            "hits": hits, "missed": missed, "extra": extra, "unverifiable": unverifiable}


def score_run(run: dict, key: Key, run_name: str = "") -> dict:
    row = {"run": run_name, "case": key.case, "approach": run["approach"], "model": run["model"],
           "latency_s": run["latency_s"], "input_tokens": run["input_tokens"], "output_tokens": run["output_tokens"],
           "tool_calls": run["tool_calls"], "unknown_files": len(run.get("unknown_files") or []), "error": run.get("error")}
    plan = run.get("plan")
    if not plan:
        return {**row, "files": None, "code_files": None, "breakpoints": None}
    predicted = {(f["repo"], norm_path(f["file"])) for f in plan["files_to_change"]}
    return {**row,
            "files": score_files(predicted, key.changed_files),
            "code_files": score_files(predicted - key.release_files, key.changed_files - key.release_files),
            "breakpoints": score_breakpoints(plan["breakpoints"], key)}


# ------------------------------------------------------------------ all runs

@dataclass
class Report:
    keys: dict[str, dict] = field(default_factory=dict)     # case -> which sandbox results were used
    skipped: dict[str, str] = field(default_factory=dict)   # case -> why it has no key
    rows: list[dict] = field(default_factory=list)
    summary: list[dict] = field(default_factory=list)


def summarize(rows: list[dict]) -> list[dict]:
    """Mean per case, approach and model over its runs (runs without a plan count only in `failed`)."""
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        groups.setdefault((r["case"], r["approach"], r["model"]), []).append(r)
    out = []
    for (case, approach, model), rs in sorted(groups.items()):
        ok = [r for r in rs if r["breakpoints"] is not None]

        def avg(part: str, metric: str) -> float | None:
            values = [r[part][metric] for r in ok if r[part][metric] is not None]
            return round(mean(values), 3) if values else None

        out.append({"case": case, "approach": approach, "model": model, "runs": len(rs), "failed": len(rs) - len(ok),
                    "files_precision": avg("files", "precision"), "files_recall": avg("files", "recall"),
                    "code_files_precision": avg("code_files", "precision"), "code_files_recall": avg("code_files", "recall"),
                    "breakpoints_precision": avg("breakpoints", "precision"),
                    "breakpoints_recall": avg("breakpoints", "recall"),
                    "latency_s": round(mean(r["latency_s"] for r in rs), 1),
                    "input_tokens": round(mean(r["input_tokens"] for r in rs))})
    return out


def score_all(cases_dir: Path = CASES_DIR, runs_dir: Path = RUNS_DIR, results_dir: Path = RESULTS_DIR,
              repos_dir: Path = REPOS_DIR, only: str | None = None) -> Report:
    report = Report()
    keys: dict[str, Key] = {}
    for case_dir in sorted(p for p in cases_dir.iterdir() if (p / "case.json").exists()):
        if only and case_dir.name != only:
            continue
        try:
            key = load_key(case_dir, results_dir, repos_dir)
        except ValueError as e:
            report.skipped[case_dir.name] = str(e)
            continue
        keys[normalize_request(key.request)] = key
        report.keys[key.case] = {"core": key.core_result, "full": key.full_result}
    for path in sorted(runs_dir.glob("*.json")):
        run = json.loads(path.read_text())
        key = keys.get(normalize_request(run["request"]))
        if key:
            report.rows.append(score_run(run, key, path.name))
    report.summary = summarize(report.rows)
    return report


def fmt(value: float | None) -> str:
    return "  -  " if value is None else f"{value:.2f}"


def print_report(report: Report) -> None:
    for case, why in report.skipped.items():
        print(f"skipped {case}: {why}")
    if not report.rows:
        print("No saved runs match a case with an answer key.")
        return
    print(f"\n{'run':<44} {'files P/R':>11} {'code P/R':>11} {'breaks P/R':>11}")
    for r in report.rows:
        if r["breakpoints"] is None:
            print(f"{r['run'][:44]:<44}  no plan: {r['error']}")
            continue
        f, c, b = r["files"], r["code_files"], r["breakpoints"]
        print(f"{r['run'][:44]:<44} {fmt(f['precision'])}/{fmt(f['recall'])} {fmt(c['precision'])}/{fmt(c['recall'])} "
              f"{fmt(b['precision'])}/{fmt(b['recall'])}")
        for label, items in (("missed", b["missed"]), ("extra", b["extra"]), ("unverifiable", b["unverifiable"])):
            for item in items:
                print(f"    breakpoint {label}: {item}")
    print(f"\n{'case':<18} {'approach':<6} {'model':<20} {'runs':>4} {'files P/R':>11} {'code P/R':>11} {'breaks P/R':>11} {'latency':>8} {'tokens in':>10}")
    for s in report.summary:
        print(f"{s['case'][:18]:<18} {s['approach']:<6} {s['model'][:20]:<20} {s['runs']:>4} "
              f"{fmt(s['files_precision'])}/{fmt(s['files_recall'])} {fmt(s['code_files_precision'])}/{fmt(s['code_files_recall'])} "
              f"{fmt(s['breakpoints_precision'])}/{fmt(s['breakpoints_recall'])} {s['latency_s']:>7}s {s['input_tokens']:>10}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--case", help="score only this case id")
    parser.add_argument("--no-save", action="store_true", help="do not write data/scores/<UTC time>.json")
    args = parser.parse_args()
    report = score_all(only=args.case)
    print_report(report)
    if not args.no_save and report.rows:
        SCORES_DIR.mkdir(parents=True, exist_ok=True)
        path = SCORES_DIR / f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}.json"
        path.write_text(json.dumps(report.__dict__, indent=2))
        print(f"\nsaved: {path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
