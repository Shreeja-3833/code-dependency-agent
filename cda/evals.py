"""Batch evals: run A and/or B on every case of a split, linked to the case and labelled with a variant, then score.

    python -m cda.evals run --set dev --approach agent --runs 3 --variant baseline
    python -m cda.evals report --set dev          # compare every variant already run on the dev cases
    python -m cda.evals report --set dev --save --variant baseline --note "B as of D-28, no answer checks"

Cases carry `"split": "dev"` or `"test"` in case.json (DECISIONS.md D-34): B is tuned on dev only, and the test
cases are run once, at the end, for the numbers that are reported. Every run is a normal RunRecord in data/runs/
with its `case_id` and `variant`, so the Scorer tab and `python -m cda.score` see it too.

The report averages per case first and then across cases, so a case with more runs does not count more.
Runs call OpenAI: the user starts them.
"""
from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from statistics import mean

from cda import runs, score
from cda.runs import RunRecord

Runner = Callable[..., RunRecord]     # runner(request, case_id=..., save=False) -> RunRecord


def select_cases(split: str, ids: list[str] | None = None, cases_dir: Path | None = None) -> list[dict]:
    cases = score.list_cases(cases_dir)
    if ids:
        known = {c["id"] for c in cases}
        if missing := sorted(set(ids) - known):
            raise ValueError(f"no such case: {', '.join(missing)}")
        return [c for c in cases if c["id"] in ids]
    return [c for c in cases if split == "all" or c.get("split") == split]


def default_runners(k: int | None, max_tool_calls: int | None) -> dict[str, Runner]:
    # Imported up front, so the whole batch runs one version of the code even if files change mid-run.
    from cda import agent as agent_mod
    from cda import rag_baseline

    def rag(request: str, **kw) -> RunRecord:
        return rag_baseline.run(request, **({"k": k} if k else {}), **kw)

    def agent(request: str, **kw) -> RunRecord:
        return agent_mod.run(request, **({"max_tool_calls": max_tool_calls} if max_tool_calls else {}), **kw)

    return {"rag": rag, "agent": agent}


def run_cases(cases: list[dict], approaches: list[str], n_runs: int, variant: str,
              runners: dict[str, Runner], save: bool = True, log=print) -> list[RunRecord]:
    """Runs every approach n_runs times on every case, sequentially. A failed run is recorded, not raised."""
    records = []
    total = len(cases) * len(approaches) * n_runs
    i = 0
    for case in cases:
        for approach in approaches:
            for _ in range(n_runs):
                i += 1
                t0 = time.perf_counter()
                record = runners[approach](case["request"], case_id=case["id"], save=False)
                record.variant = variant
                if save:
                    runs.save(record, datetime.fromisoformat(record.started_at))
                status = f"error: {record.error}" if record.error else f"{record.tool_calls} tool calls"
                log(f"[{i}/{total}] {case['id']} · {approach} · {record.model} · {time.perf_counter() - t0:.0f}s · {status}")
                records.append(record)
    return records


def compare(report: score.Report, case_ids: set[str]) -> list[dict]:
    """One row per (approach, model, variant): means over cases of the per-case means."""
    groups: dict[tuple, list[dict]] = {}
    for s in report.summary:
        if s["case"] in case_ids:
            groups.setdefault((s["approach"], s["model"], s.get("variant") or ""), []).append(s)
    out = []
    for (approach, model, variant), rows in sorted(groups.items()):
        def avg(metric: str) -> float | None:
            values = [r[metric] for r in rows if r[metric] is not None]
            return round(mean(values), 3) if values else None

        out.append({"approach": approach, "model": model, "variant": variant or None, "cases": len(rows),
                    "runs": sum(r["runs"] for r in rows), "failed": sum(r["failed"] for r in rows),
                    "accuracy": avg("accuracy"), "breakpoints_accuracy": avg("breakpoints_accuracy"),
                    "code_files_accuracy": avg("code_files_accuracy"),
                    "breakpoints_precision": avg("breakpoints_precision"), "breakpoints_recall": avg("breakpoints_recall"),
                    "code_files_precision": avg("code_files_precision"), "code_files_recall": avg("code_files_recall"),
                    "bumps_exact": avg("bumps_exact"),
                    "latency_s": avg("latency_s"), "input_tokens": avg("input_tokens"),
                    "per_case": {r["case"]: r["accuracy"] for r in rows}})
    return out


def print_compare(rows: list[dict], case_ids: list[str], skipped: dict[str, str]) -> None:
    f = score.fmt
    for case, why in skipped.items():
        if case in case_ids:
            print(f"no answer key for {case}: {why}")
    if not rows:
        print("No scored runs for these cases yet.")
        return
    print(f"\n{'approach':<6} {'model':<20} {'variant':<14} {'cases':>5} {'runs':>4} {'acc':>5} {'bp acc':>6} "
          f"{'bp P/R':>11} {'code acc':>8} {'code P/R':>11} {'bumps':>5} {'latency':>8} {'tokens in':>9}")
    for r in rows:
        print(f"{r['approach']:<6} {r['model'][:20]:<20} {(r['variant'] or '-')[:14]:<14} {r['cases']:>5} "
              f"{r['runs']:>4} {f(r['accuracy'])} {f(r['breakpoints_accuracy']):>6} "
              f"{f(r['breakpoints_precision'])}/{f(r['breakpoints_recall'])} {f(r['code_files_accuracy']):>8} "
              f"{f(r['code_files_precision'])}/{f(r['code_files_recall'])} {f(r.get('bumps_exact'))} {r['latency_s'] or 0:>7.1f}s {r['input_tokens'] or 0:>9.0f}")
    print("\naccuracy per case:")
    print(f"{'':<42}" + "".join(f"{c[:14]:>15}" for c in case_ids))
    for r in rows:
        label = f"{r['approach']} {r['model'].split(':')[-1]} {r['variant'] or '-'}"
        print(f"{label[:42]:<42}" + "".join(f"{f(r['per_case'].get(c)):>15}" for c in case_ids))


RESULTS_MD = Path(__file__).resolve().parent.parent / "evals" / "RESULTS.md"
RESULTS_HEADER = """# Eval results

Written by `python -m cda.evals report --save --variant <label>`, one section per variant and case set, newest first.
Saving a variant again replaces its section. Raw runs are in `data/runs/` (git-ignored); the scoring rules are in
DECISIONS.md D-30 and D-32, the dev/test split in D-34. Accuracy is averaged per case first, then across cases.

"""


def _pct(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:.0f}%"


def markdown_section(rows: list[dict], case_ids: list[str], variant: str, set_label: str, note: str | None,
                     date: str) -> str:
    """The RESULTS.md section for one variant: rows are compare() rows of that variant only."""
    pr = lambda p, r: f"{_pct(p)} / {_pct(r)}"     # noqa: E731
    models = ", ".join(sorted({f"{'A' if r['approach'] == 'rag' else 'B'} `{r['model'].split(':')[-1]}`" for r in rows}))
    lines = [f"<!-- variant:{variant} set:{set_label} -->", f"## {variant} · {set_label} · {date}", "",
             f"Models: {models or '-'}. Cases: {len(case_ids)}."]
    if note:
        lines += ["", note.strip()]
    lines += ["", "| Approach | Model | Cases | Runs | Accuracy | Breakpoints acc | Breakpoints P / R | Code files acc | "
                  "Code files P / R | Bumps right | Latency | Tokens in |",
              "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for r in rows:
        runs_ = f"{r['runs']}" + (f" ({r['failed']} failed)" if r["failed"] else "")
        lines.append(f"| {'A' if r['approach'] == 'rag' else 'B'} | `{r['model'].split(':')[-1]}` | {r['cases']} | {runs_} | "
                     f"**{_pct(r['accuracy'])}** | {_pct(r['breakpoints_accuracy'])} | "
                     f"{pr(r['breakpoints_precision'], r['breakpoints_recall'])} | {_pct(r['code_files_accuracy'])} | "
                     f"{pr(r['code_files_precision'], r['code_files_recall'])} | {_pct(r.get('bumps_exact'))} | {r['latency_s'] or 0:.0f} s | "
                     f"{r['input_tokens'] or 0:,.0f} |")
    lines += ["", "Accuracy per case:", "",
              "| Case | " + " | ".join(f"{'A' if r['approach'] == 'rag' else 'B'}" for r in rows) + " |",
              "| --- | " + " | ".join("---" for _ in rows) + " |"]
    for c in case_ids:
        lines.append(f"| `{c}` | " + " | ".join(_pct(r["per_case"].get(c)) for r in rows) + " |")
    return "\n".join(lines) + "\n"


def save_section(section: str, path: Path = RESULTS_MD) -> None:
    """Puts the section at the top of RESULTS.md, replacing an earlier section for the same variant and set."""
    marker = section.splitlines()[0]
    text = path.read_text() if path.exists() else RESULTS_HEADER
    if not text.startswith("# Eval results"):
        text = RESULTS_HEADER + text
    head, _, body = text.partition("\n<!-- variant:")
    blocks = [("<!-- variant:" + b).rstrip("\n") + "\n" for b in body.split("\n<!-- variant:")] if body else []
    blocks = [b for b in blocks if b.splitlines()[0] != marker]
    path.write_text(head.rstrip("\n") + "\n\n" + "\n".join([section, *blocks]))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "report"):
        p = sub.add_parser(name)
        p.add_argument("--set", choices=["dev", "test", "all"], default="dev")
        p.add_argument("--case", action="append", help="only this case (repeatable); overrides --set")
    r = sub.choices["run"]
    r.add_argument("--approach", choices=["rag", "agent", "both"], default="agent")
    r.add_argument("--runs", type=int, default=1, help="runs per case and approach")
    r.add_argument("--variant", required=True, help="label for this code version, e.g. baseline or fix1")
    r.add_argument("--k", type=int, help="A: chunks retrieved (default: the baseline's)")
    r.add_argument("--max-tool-calls", type=int, help="B: tool budget (default: the agent's)")
    r.add_argument("--allow-no-key", action="store_true", help="also run cases the sandbox has not keyed yet")
    rep = sub.choices["report"]
    rep.add_argument("--save", action="store_true", help="write this variant's section to evals/RESULTS.md")
    rep.add_argument("--variant", help="with --save: the variant to write (required)")
    rep.add_argument("--note", help="with --save: one line on what this variant changed")
    args = parser.parse_args(argv)

    cases = select_cases(args.set, args.case)
    if args.command == "run":
        if args.runs < 1:
            parser.error("--runs must be at least 1")
        report = score.score_all()
        if not args.allow_no_key:
            unkeyed = [c["id"] for c in cases if c["id"] in report.skipped]
            if unkeyed:
                print(f"skipping cases with no sandbox answer key yet: {', '.join(unkeyed)} (run them in the sandbox, "
                      f"or pass --allow-no-key)", file=sys.stderr)
            cases = [c for c in cases if c["id"] not in report.skipped]
        if not cases:
            parser.error("no cases to run")
        approaches = ["rag", "agent"] if args.approach == "both" else [args.approach]
        run_cases(cases, approaches, args.runs, args.variant, default_runners(args.k, args.max_tool_calls))

    if args.command == "report" and args.save and not args.variant:
        parser.error("--save needs --variant")

    report = score.score_all()
    ids = [c["id"] for c in cases]
    rows = compare(report, set(ids))
    print_compare(rows, ids, report.skipped)
    if args.command == "report" and args.save:
        mine = [r for r in rows if r["variant"] == args.variant]
        if not mine:
            parser.error(f"no scored runs with variant {args.variant!r} for these cases")
        keyed = [c for c in ids if any(c in r["per_case"] for r in mine)]
        set_label = ", ".join(args.case) if args.case else args.set
        save_section(markdown_section(mine, keyed, args.variant, set_label, args.note,
                                      datetime.now().strftime("%Y-%m-%d")))
        print(f"\nsaved section {args.variant!r} ({set_label}) to {RESULTS_MD.relative_to(RESULTS_MD.parent.parent)}")


if __name__ == "__main__":
    main()
