"""The batch eval runner with fake runners: no OpenAI."""
import json

import pytest

from cda import evals, runs, score
from cda.runs import RunRecord


def write_case(cases, case_id, split):
    (cases / case_id).mkdir(parents=True)
    (cases / case_id / "case.json").write_text(json.dumps({"id": case_id, "split": split, "request": f"do {case_id}"}))


@pytest.fixture
def cases(tmp_path):
    d = tmp_path / "cases"
    write_case(d, "d1", "dev")
    write_case(d, "d2", "dev")
    write_case(d, "t1", "test")
    return d


def test_select_cases_by_split_and_id(cases):
    assert [c["id"] for c in evals.select_cases("dev", cases_dir=cases)] == ["d1", "d2"]
    assert [c["id"] for c in evals.select_cases("test", cases_dir=cases)] == ["t1"]
    assert len(evals.select_cases("all", cases_dir=cases)) == 3
    assert [c["id"] for c in evals.select_cases("dev", ["t1"], cases_dir=cases)] == ["t1"]
    with pytest.raises(ValueError):
        evals.select_cases("dev", ["nope"], cases_dir=cases)


def fake_record(approach, request, case_id, error=None):
    return RunRecord(approach=approach, request=request, model="test", k=None, started_at="2026-12-09T10:00:00+00:00",
                     latency_s=0, input_tokens=0, output_tokens=0, requests=0, tool_calls=0, retrieved=[], plan=None,
                     case_id=case_id, error=error)


def test_run_cases_links_labels_and_saves(cases, tmp_path, monkeypatch):
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path / "runs")
    seen = []

    def runner(approach):
        def go(request, case_id=None, save=True):
            assert save is False            # the runner saves, after setting the variant
            seen.append((approach, case_id))
            return fake_record(approach, request, case_id, error="boom" if case_id == "d2" else None)
        return go

    records = evals.run_cases(evals.select_cases("dev", cases_dir=cases), ["rag", "agent"], 2, "fix1",
                              {"rag": runner("rag"), "agent": runner("agent")}, log=lambda *_: None)
    assert len(records) == 8 and seen.count(("agent", "d1")) == 2
    assert all(r.variant == "fix1" and r.saved_to for r in records)
    saved = [json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json")]
    assert saved and all(s["variant"] == "fix1" for s in saved)


def summary_row(case, variant, acc, runs_=1):
    metrics = dict.fromkeys(["files_precision", "files_recall", "code_files_precision", "code_files_recall",
                             "breakpoints_precision", "breakpoints_recall", "breakpoints_accuracy",
                             "code_files_accuracy", "bumps_exact"], acc)
    return {"case": case, "approach": "agent", "model": "openai:gpt-4.1", "variant": variant, "runs": runs_,
            "failed": 0, "accuracy": acc, "latency_s": 20.0, "input_tokens": 1000, **metrics}


def test_compare_weights_cases_equally_and_keeps_variants_apart():
    report = score.Report(summary=[summary_row("d1", "baseline", 1.0, runs_=5), summary_row("d2", "baseline", 0.0),
                                   summary_row("d1", "fix1", 0.5), summary_row("t1", "baseline", 0.9)])
    rows = evals.compare(report, {"d1", "d2"})
    by_variant = {r["variant"]: r for r in rows}
    assert by_variant["baseline"]["accuracy"] == 0.5 and by_variant["baseline"]["cases"] == 2   # t1 left out
    assert by_variant["fix1"]["accuracy"] == 0.5 and by_variant["fix1"]["per_case"] == {"d1": 0.5}


def test_score_rows_carry_the_variant():
    key = score.Key(case="c", request="r", changed_files=set(), release_files=set(), breakpoints=[], not_built=set(),
                    core_result="", full_result="")
    run = {"approach": "agent", "request": "r", "model": "m", "variant": "fix1", "latency_s": 1, "input_tokens": 1,
           "output_tokens": 1, "tool_calls": 1, "plan": None}
    row = score.score_run(run, key)
    assert row["variant"] == "fix1"
    assert score.summarize([row])[0]["variant"] == "fix1"


def test_results_md_sections_newest_first_and_replaced(tmp_path):
    rows = evals.compare(score.Report(summary=[summary_row("d1", "baseline", 0.5), summary_row("d2", "baseline", 1.0)]),
                         {"d1", "d2"})
    path = tmp_path / "RESULTS.md"
    evals.save_section(evals.markdown_section(rows, ["d1", "d2"], "baseline", "dev", "note-one", "2026-12-09"), path)
    evals.save_section(evals.markdown_section(rows, ["d1", "d2"], "fix1", "dev", None, "2026-12-09"), path)
    evals.save_section(evals.markdown_section(rows, ["d1", "d2"], "baseline", "dev", "note-two", "2026-12-10"), path)
    text = path.read_text()
    assert text.startswith("# Eval results")
    assert text.count("<!-- variant:baseline set:dev -->") == 1 and "note-one" not in text and "note-two" in text
    assert text.index("variant:baseline") < text.index("variant:fix1")       # the newest save is on top
    assert "| B | `gpt-4.1` | 2 | 2 | **75%** |" in text and "| `d1` | 50% |" in text
    assert "| 75% / 75% | 75% | 20 s |" in text                                # bumps right, then latency


def test_bumps_are_scored_against_the_released_packages():
    key = score.Key(case="c", request="r", changed_files=set(), release_files=set(), breakpoints=[], not_built=set(),
                    core_result="", full_result="", packages={"eShop.Catalog.Contracts"})

    def run(bumps):
        return {"approach": "agent", "request": "r", "model": "m", "latency_s": 1, "input_tokens": 1, "output_tokens": 1,
                "tool_calls": 1, "plan": {"files_to_change": [], "breakpoints": [], "workflow": [
                    {"order": 1, "repo": "catalog", "action": "", "files": [],
                     "package_bumps": [{"package": b, "from_version": "1", "to_version": "2"} for b in bumps]}]}}

    assert score.score_run(run(["eShop.Catalog.Contracts"]), key)["bumps"] == {"exact": True, "extra": [], "missed": []}
    wrong = score.score_run(run(["eShop.Ordering.Contracts"]), key)["bumps"]
    assert wrong == {"exact": False, "extra": ["eShop.Ordering.Contracts"], "missed": ["eShop.Catalog.Contracts"]}
