"""The scorer on synthetic sandbox results and runs: no Docker, no OpenAI."""
import json
from pathlib import Path

import pytest

from cda import score

REQUEST = "Rename OrderId on the stock confirmed event"
HANDLER = "src/Ordering.API/Handler.cs"


def write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))


@pytest.fixture
def world(tmp_path):
    """A case, its core and full sandbox results, and a repos dir with the failing test's class."""
    cases, results, repos, runs = (tmp_path / d for d in ("cases", "results", "repos", "runs"))
    write(cases / "c1" / "case.json", {"id": "c1", "request": REQUEST, "releases": {"eShop.Catalog.Contracts": "1.0.1"}})
    releases = [{"package": "eShop.Catalog.Contracts", "version": "1.0.1", "publisher_repo": "catalog",
                 "project": "src/Catalog.Contracts/Catalog.Contracts.csproj", "consumers": ["ordering", "contracts"]}]
    write(results / "20261208T100000-c1-core.json", {
        "error": None, "passed": False, "releases": releases, "changed_files": [],
        "breakpoints": [{"kind": "compile", "repo": "ordering", "file": HANDLER, "codes": ["CS1061"]},
                        {"kind": "test", "repo": "contracts", "project": "Contracts.Tests",
                         "test": "ContractSurfaceTests.Public_surface"}],
        "test_projects": [{"repo": "ordering", "project": "Ordering.UnitTests", "status": "not_built"},
                          {"repo": "contracts", "project": "Contracts.Tests", "status": "failed"}]})
    write(results / "20261208T110000-c1-full.json", {
        "error": None, "passed": True, "releases": releases, "breakpoints": [], "test_projects": [],
        "changed_files": ["catalog/src/Catalog.Contracts/Event.cs", "catalog/src/Catalog.Contracts/Catalog.Contracts.csproj",
                          "ordering/Directory.Packages.props", f"ordering/{HANDLER}",
                          "contracts/Directory.Packages.props", "contracts/tests/Contracts.Tests/approved/x.txt"]})
    write(repos / "contracts" / "tests" / "Contracts.Tests" / "ContractSurfaceTests.cs",
          "namespace X;\npublic class ContractSurfaceTests\n{\n}\n")
    return cases, results, repos, runs


def run(files, breakpoints, request=REQUEST, approach="agent"):
    return {"approach": approach, "request": request, "model": "openai:gpt-4.1", "latency_s": 20.0,
            "input_tokens": 1000, "output_tokens": 100, "tool_calls": 5, "unknown_files": [], "error": None,
            "plan": {"summary": "", "workflow": [], "assumptions": [],
                     "files_to_change": [{"repo": r, "file": f, "change": ""} for r, f in files],
                     "breakpoints": [{"repo": r, "file": f, "symbol": s, "kind": k, "reason": "", "covering_tests": []}
                                     for r, f, s, k in breakpoints]}}


def test_key_takes_breakpoints_from_core_and_files_from_full(world):
    cases, results, repos, _ = world
    key = score.load_key(cases / "c1", results, repos)
    assert ("ordering", HANDLER) in key.changed_files and len(key.changed_files) == 6
    assert key.release_files == {("catalog", "src/Catalog.Contracts/Catalog.Contracts.csproj"),
                                 ("ordering", "Directory.Packages.props"), ("contracts", "Directory.Packages.props")}
    test = next(b for b in key.breakpoints if b["kind"] == "test")
    assert test["file"] == "tests/Contracts.Tests/ContractSurfaceTests.cs"     # resolved from the test class
    assert key.not_built == {("ordering", "Ordering.UnitTests")}


def test_key_is_refused_when_full_phase_failed(world):
    cases, results, repos, _ = world
    write(results / "20261208T120000-c1-full.json", {"error": None, "passed": False, "releases": [], "changed_files": [],
                                                    "breakpoints": [], "test_projects": []})   # newest one wins
    with pytest.raises(ValueError, match="did not pass"):
        score.load_key(cases / "c1", results, repos)


def test_breakpoints_match_by_file_or_test_name_and_skip_unbuildable_projects(world):
    cases, results, repos, _ = world
    key = score.load_key(cases / "c1", results, repos)
    result = score.score_breakpoints(run([], [
        ("ordering", "./" + HANDLER, "Handler.Handle", "compile"),                                  # hit by file
        ("contracts", "tests/Contracts.Tests/Other.cs", "eShop.ContractSurfaceTests.Public_surface(string)", "test"),  # hit by name
        ("catalog", HANDLER, "Handler.Handle", "compile"),                                          # wrong repo
        ("ordering", "tests/Ordering.UnitTests/HandlerTests.cs", "HandlerTests.Works", "test"),     # cannot be checked
    ])["plan"]["breakpoints"], key)
    assert len(result["hits"]) == 2 and result["missed"] == []
    assert [i["label"] for i in result["extra"]] == [f"catalog/{HANDLER} Handler.Handle (compile)"]
    assert result["hits"][0]["matches"] == [f"ordering/{HANDLER} (compile error)"]
    assert len(result["unverifiable"]) == 1
    assert result["precision"] == 0.667 and result["recall"] == 1.0


def test_files_scored_with_and_without_release_files(world):
    cases, results, repos, _ = world
    key = score.load_key(cases / "c1", results, repos)
    row = score.score_run(run([("catalog", "src/Catalog.Contracts/Event.cs"), ("ordering", "Directory.Packages.props"),
                               ("catalog", "Directory.Packages.props")], []), key)
    assert row["files"]["precision"] == 0.667 and row["files"]["recall"] == 0.333
    assert row["files"]["extra"] == ["catalog/Directory.Packages.props"]
    assert row["code_files"]["recall"] == 0.333            # 1 of 3 code files (event, handler, approved snapshot)
    assert row["breakpoints"]["precision"] is None and row["breakpoints"]["recall"] == 0.0


def test_score_all_matches_runs_by_request_text_and_averages(world):
    cases, results, repos, runs = world
    write(runs / "a.json", run([], [("ordering", HANDLER, "Handler.Handle", "compile")], request="  rename orderid ON the stock confirmed event "))
    write(runs / "b.json", run([], [], approach="rag"))
    write(runs / "other.json", run([], [], request="something else"))
    failed = run([], [])
    failed.update(plan=None, error="UsageLimitExceeded")
    write(runs / "c.json", failed)
    report = score.score_all(cases, runs, results, repos)
    assert [r["run"] for r in report.rows] == ["a.json", "b.json", "c.json"]
    agent = next(s for s in report.summary if s["approach"] == "agent")
    assert agent["runs"] == 2 and agent["failed"] == 1 and agent["breakpoints_recall"] == 0.5


def test_case_without_sandbox_result_is_skipped(world, tmp_path):
    cases, _, repos, runs = world
    report = score.score_all(cases, runs, tmp_path / "empty", repos)
    assert "c1" in report.skipped and report.rows == []


def test_accuracy_counts_correct_over_everything_either_side_named(world):
    cases, results, repos, _ = world
    key = score.load_key(cases / "c1", results, repos)
    row = score.score_run(run([("catalog", "src/Catalog.Contracts/Event.cs"), ("catalog", "src/Nope.cs")],
                              [("ordering", HANDLER, "Handler.Handle", "compile"),
                               ("catalog", HANDLER, "Handler.Handle", "compile")]), key)
    assert row["breakpoints"]["accuracy"] == 0.333      # 1 found / (1 found + 1 extra + 1 missed)
    assert row["code_files"]["accuracy"] == 0.25        # 1 / (1 + 1 extra + 2 missed code files)
    assert row["accuracy"] == 0.291                 # mean of the two
    assert score.accuracy(0, 0, 0) == 1.0               # nothing predicted for a change that breaks nothing
