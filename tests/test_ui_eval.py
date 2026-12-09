"""The inspector's Sandbox and Scorer tabs, and linking runs to cases. No Docker, no OpenAI: the sandbox
process is faked, and cases, runs and results live in tmp_path."""
import io
import json

import pytest

from cda import runs, sandbox, score
from cda.ui import server

REQUEST = "Rename OrderId on the stock confirmed event"
HANDLER = "src/Ordering.API/Handler.cs"


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))


def result(case, phase, passed, breakpoints, changed, test_projects=()):
    return {"case": case, "phase": phase, "passed": passed, "error": None, "started_at": "2026-12-08T10:00:00+00:00",
            "latency_s": 30.0, "releases": [], "changed_files": changed, "compile_errors": [], "failed_tests": [],
            "breakpoints": breakpoints, "test_projects": list(test_projects), "steps": []}


@pytest.fixture
def world(tmp_path, monkeypatch):
    cases, results, run_dir = tmp_path / "cases", tmp_path / "results", tmp_path / "runs"
    monkeypatch.setattr(score, "CASES_DIR", cases)
    monkeypatch.setattr(sandbox, "RESULTS_DIR", results)
    monkeypatch.setattr(runs, "RUNS_DIR", run_dir)
    monkeypatch.setattr(server, "JOBS", server.Jobs())
    write(cases / "c1" / "case.json", {"id": "c1", "request": REQUEST, "releases": {}, "notes": "n"})
    write(cases / "c1" / "core" / "ordering.patch", "diff --git a/x b/x\n")
    write(cases / "c1" / "fix" / "ordering.patch", "diff --git a/y b/y\n")
    run_dir.mkdir()
    return cases, results, run_dir


def add_key(results):
    write(results / "20261208T100000-c1-core.json",
          result("c1", "core", False, [{"kind": "compile", "repo": "ordering", "file": HANDLER, "codes": ["CS1061"]}], []))
    write(results / "20261208T100100-c1-full.json", result("c1", "full", True, [], [f"ordering/{HANDLER}"]))


def add_run(run_dir, name, request, approach="agent", case_id=None, breakpoints=()):
    write(run_dir / name, {
        "approach": approach, "request": request, "model": "openai:gpt-4.1", "k": None, "started_at": "2026-12-08T11:00:00+00:00",
        "latency_s": 20.0, "input_tokens": 1000, "output_tokens": 100, "requests": 3, "tool_calls": 5, "retrieved": [],
        "unknown_files": [], "error": None, "case_id": case_id,
        "plan": {"summary": "", "workflow": [], "assumptions": [],
                 "files_to_change": [{"repo": "ordering", "file": HANDLER, "change": ""}],
                 "breakpoints": [{"repo": r, "file": f, "symbol": s, "kind": "compile", "reason": "", "covering_tests": []}
                                 for r, f, s in breakpoints]}})


# ------------------------------------------------------------------ cases and sandbox results

def test_cases_show_patches_and_whether_the_key_is_ready(world):
    _, results, _ = world
    [c] = server.api_cases({})
    assert c["id"] == "c1" and c["core"] == ["ordering"] and not c["key"]["ready"]
    add_key(results)
    [c] = server.api_cases({})
    assert c["key"]["ready"] and c["latest"]["core"]["breakpoints"] == 1 and c["latest"]["full"]["passed"]
    detail = server.api_case({"id": "c1"})
    assert detail["patches"]["core"]["ordering"].startswith("diff --git")


@pytest.mark.parametrize("case_id", ["", "../c1", "C1", "missing", "c1/../c1"])
def test_case_ids_are_checked(world, case_id):
    with pytest.raises(ValueError):
        server.api_case({"id": case_id})


def test_sandbox_results_are_listed_and_names_are_checked(world):
    _, results, _ = world
    add_key(results)
    listed = server.api_sandbox_results({"case": "c1"})
    assert [r["phase"] for r in listed] == ["full", "core"]
    assert server.api_sandbox_result({"name": listed[0]["name"]})["result"]["passed"]
    for name in ["../x.json", "20261208T100000-c1-core.txt", "x.json"]:
        with pytest.raises(ValueError):
            server.api_sandbox_result({"name": name})


# ------------------------------------------------------------------ starting the sandbox

class FakeProcess:
    def __init__(self, lines, on_exit=lambda: None):
        self.stdout = io.StringIO("".join(f"{line}\n" for line in lines))
        self.on_exit = on_exit

    def wait(self):
        self.on_exit()
        return 0


def test_sandbox_start_runs_the_cli_in_the_background_without_the_openai_key(world, monkeypatch):
    _, results, _ = world
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    seen = {}

    def popen(cmd, **kwargs):
        seen.update(cmd=cmd, env=kwargs["env"])
        return FakeProcess(["c1 · phase core · FAILED", "saved: x"], on_exit=lambda: add_key(results))

    job = server.api_sandbox_start({"case": "c1", "phase": "core", "skip_host": True}, popen=popen)
    assert seen["cmd"][-5:] == ["run", str(score.CASES_DIR / "c1"), "--phase", "core", "--skip-host"]
    assert "OPENAI_API_KEY" not in seen["env"]
    for _ in range(100):                          # the follower thread finishes almost at once
        view = server.api_sandbox_job({"id": job["id"]})["job"]
        if view["status"] != "running":
            break
        import time
        time.sleep(0.01)
    assert view["status"] == "done" and view["log"][0].startswith("c1 · phase core")
    assert view["results"] == ["20261208T100000-c1-core.json", "20261208T100100-c1-full.json"]


def test_sandbox_start_checks_input_and_runs_one_at_a_time(world):
    def popen(*_, **__):
        raise AssertionError("must not start")
    for body in [{"case": "nope"}, {"case": "c1", "phase": "all"}, {}]:
        with pytest.raises(ValueError):
            server.api_sandbox_start(body, popen=popen)
    server.JOBS.jobs["busy"] = server.Job(id="busy", case="c1", phase="both", skip_host=False, started_at="t")
    with pytest.raises(ValueError, match="already in progress"):
        server.api_sandbox_start({"case": "c1"}, popen=popen)
    assert server.api_sandbox_job({})["job"]["id"] == "busy"


# ------------------------------------------------------------------ linking runs and scoring

def test_runs_are_scored_by_case_link_even_when_the_wording_differs(world):
    _, results, run_dir = world
    add_key(results)
    add_run(run_dir, "20261208T110000-agent-a.json", "Please rename that field", case_id="c1",
            breakpoints=[("ordering", HANDLER, "Handler.Handle")])
    add_run(run_dir, "20261208T110100-rag-b.json", "Something worded differently", approach="rag")

    report = server.api_scores({})
    assert [r["run"] for r in report["rows"]] == ["20261208T110000-agent-a.json"]
    row = report["rows"][0]
    assert row["matched_by"] == "case" and row["breakpoints"]["recall"] == 1.0
    assert row["summary"][0].startswith("Breakpoints: found 1 of the 1")
    assert [u["run"] for u in report["unlinked"]] == ["20261208T110100-rag-b.json"]

    server.api_link({"run": "20261208T110100-rag-b.json", "case": "c1"})
    report = server.api_scores({})
    assert len(report["rows"]) == 2 and not report["unlinked"]
    assert json.loads((run_dir / "20261208T110100-rag-b.json").read_text())["case_id"] == "c1"


def test_link_checks_the_run_and_the_case(world):
    _, _, run_dir = world
    add_run(run_dir, "20261208T110000-agent-a.json", "x")
    for body in [{"run": "../x.json", "case": "c1"}, {"run": "missing.json", "case": "c1"},
                 {"run": "20261208T110000-agent-a.json", "case": "../c1"}]:
        with pytest.raises(ValueError):
            server.api_link(body)
    assert server.api_link({"run": "20261208T110000-agent-a.json", "case": None})["case_id"] is None


def test_start_records_the_case_and_rejects_unknown_ones(world):
    seen = {}

    def runner(request, k, case_id=None):
        seen["case_id"] = case_id
        raise RuntimeError("stop here")             # the run itself is covered in test_ui_runs

    with pytest.raises(ValueError):
        server.api_start({"request": "x", "case": "nope"}, runners={"rag": runner, "agent": runner})
    assert "case_id" not in seen
    with pytest.raises(RuntimeError):
        server.api_start({"request": "x", "case": "c1"}, runners={"rag": runner, "agent": runner})
    assert seen["case_id"] == "c1"
