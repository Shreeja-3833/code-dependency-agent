"""The inspector's Runs tab endpoints (Approach A and B). Offline: runners are faked or use TestModel."""
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest
from pydantic_ai.models.test import TestModel

from cda import agent, rag_baseline, runs
from cda.ingest import CODEGRAPH_JSON
from cda.ui import server
from cda.vector_index import SearchHit

HIT = SearchHit(chunk_id="Catalog.Contracts|T:X@src/X.cs:3", symbol="Catalog.Contracts|T:X", repo="catalog",
                file="src/X.cs", start_line=3, end_line=3, kind="type", score=0.5, text="public record X(int OrderId);")

needs_codegraph = pytest.mark.skipif(not CODEGRAPH_JSON.exists(), reason="run python -m cda.ingest first")


@pytest.fixture
def runs_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path)
    return tmp_path


def write_run(directory, name, **fields):
    record = {"approach": "rag", "request": "Rename OrderId", "model": "test", "k": 12,
              "started_at": "2026-12-01T16:09:44+00:00", "latency_s": 1.0, "input_tokens": 1, "output_tokens": 1,
              "requests": 1, "tool_calls": 0, "retrieved": [], "unknown_files": [], "error": None,
              "plan": {"summary": "s", "files_to_change": [{}], "workflow": [], "breakpoints": [{}, {}], "assumptions": []}}
    record.update(fields)
    (directory / name).write_text(json.dumps(record))


def test_runs_lists_both_approaches_newest_first_and_skips_others(runs_dir):
    write_run(runs_dir, "20261201T100000-rag-a.json")
    write_run(runs_dir, "20261202T100000-rag-b.json", unknown_files=["catalog/x.cs"], error=None)
    write_run(runs_dir, "20261203T100000-agent-c.json", approach="agent", tool_calls=7)
    write_run(runs_dir, "20261204T100000-other-d.json", approach="other")
    (runs_dir / "20261205T100000-broken.json").write_text("{not json")

    listed = server.api_runs({})

    assert [r["name"] for r in listed] == ["20261203T100000-agent-c.json", "20261202T100000-rag-b.json",
                                           "20261201T100000-rag-a.json"]
    assert listed[0]["approach"] == "agent" and listed[0]["tool_calls"] == 7
    assert listed[1]["files"] == 1 and listed[1]["breakpoints"] == 2 and listed[1]["unknown_files"] == 1


def test_runs_is_empty_when_no_runs_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path / "missing")
    assert server.api_runs({}) == []


def test_run_wraps_the_record_so_its_error_field_is_not_a_failed_call(runs_dir):
    write_run(runs_dir, "20261201T100000-rag-a.json", error="ValidationError: bad output", plan=None)
    out = server.api_run({"name": "20261201T100000-rag-a.json"})
    assert "error" not in out and out["run"]["error"] == "ValidationError: bad output"


@pytest.mark.parametrize("name", ["../secrets.json", "..%2Fx.json", "/etc/passwd", "a/b.json", "run.txt", ""])
def test_run_rejects_names_that_are_not_a_run_file(runs_dir, name):
    with pytest.raises(ValueError):
        server.api_run({"name": name})


@pytest.mark.parametrize("body", [{}, {"request": "   "}, {"request": "x" * 4001}, {"request": "ok", "k": 0},
                                  {"request": "ok", "k": 31}, {"request": "ok", "k": "many"},
                                  {"request": "ok", "approach": "other"},
                                  {"request": "ok", "approach": "agent", "max_tool_calls": 0},
                                  {"request": "ok", "approach": "agent", "max_tool_calls": 41}])
def test_start_validates_input_before_running(body):
    def runner(*_, **__):
        raise AssertionError("must not run")
    with pytest.raises(ValueError):
        server.api_start(body, runners={"rag": runner, "agent": runner})


@needs_codegraph
def test_start_runs_approach_a_and_returns_the_saved_record(runs_dir):
    def runner(request, k, case_id=None):
        return rag_baseline.run(request, k=k, model=TestModel(), retriever=lambda q, n: [HIT], case_id=case_id)

    out = server.api_start({"request": "Rename OrderId", "k": 5}, runners={"rag": runner})

    assert out["name"] and (runs_dir / out["name"]).is_file()
    assert out["run"]["k"] == 5 and out["run"]["approach"] == "rag"
    assert out["run"]["retrieved"][0]["in_index"] in (True, False)
    assert server.api_runs({})[0]["name"] == out["name"]


@needs_codegraph
def test_start_runs_approach_b_with_its_tool_budget(runs_dir):
    def runner(request, max_tool_calls, case_id=None):
        return agent.run(request, model=TestModel(), max_tool_calls=max_tool_calls, retriever=lambda q, n, repo: [HIT],
                         case_id=case_id)

    out = server.api_start({"request": "Rename OrderId", "approach": "agent", "max_tool_calls": 3},
                           runners={"agent": runner})

    assert out["run"]["approach"] == "agent" and out["run"]["tool_log"]
    assert server.api_runs({})[0]["approach"] == "agent"


def test_post_requires_json_content_type(monkeypatch):
    """A plain form POST from another website (no preflight) must not start a run."""
    started = []
    monkeypatch.setattr(server, "api_start", lambda body: started.append(body) or {"name": None, "run": {}})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}/api/run"
    try:
        form = urllib.request.Request(url, data=b"request=x", method="POST",
                                      headers={"Content-Type": "application/x-www-form-urlencoded"})
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(form)
        assert err.value.code == 415 and not started

        ok = urllib.request.Request(url, data=b'{"request": "x"}', method="POST",
                                    headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(ok) as res:
            assert res.status == 200
        assert started == [{"request": "x"}]
    finally:
        httpd.shutdown()
