"""Approach B, the agent. Offline: models are TestModel or a scripted FunctionModel; search is faked."""
import json
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel

from cda import agent, rag_baseline, runs
from cda.graph import CodeGraph
from cda.ingest import CODEGRAPH_JSON
from cda.prompts import BASE_INSTRUCTIONS
from cda.vector_index import SearchHit

needs_codegraph = pytest.mark.skipif(not CODEGRAPH_JSON.exists(), reason="run python -m cda.ingest first")

EVENT_FILE = "src/Ordering.Domain/Events/OrderStartedDomainEvent.cs"
BUYER_FILE = "src/Ordering.Domain/AggregatesModel/BuyerAggregate/Buyer.cs"
ORDER_FILE = "src/Ordering.Domain/AggregatesModel/OrderAggregate/Order.cs"
HANDLER = "ValidateOrAddBuyerAggregateWhenOrderStartedDomainEventHandler"
HIT = SearchHit(chunk_id=f"Ordering.Domain|T:E@{EVENT_FILE}:7", symbol="Ordering.Domain|T:E", repo="ordering",
                file=EVENT_FILE, start_line=7, end_line=11, kind="type", score=0.47,
                text="public record class OrderStartedDomainEvent(Order Order, string UserId, string UserName, string PaymentToken);")


@pytest.fixture(scope="module")
def graph():
    return CodeGraph.load(CODEGRAPH_JSON)


def ctx(graph, **kw):
    return SimpleNamespace(deps=agent.Deps(graph=graph, retriever=lambda q, n, repo: [HIT], **kw))


# ------------------------------------------------------------------ tools

@needs_codegraph
def test_uses_follows_the_handler_to_the_buyer_it_creates(graph):
    out = agent.uses(ctx(graph), HANDLER)
    targets = {(u["edge"], u["name"]) for u in out["uses"]}
    assert ("calls", "Buyer.Buyer(string, string)") in targets
    assert ("accesses", "OrderStartedDomainEvent.UserName") in targets
    assert any(u["file"] == BUYER_FILE for u in out["uses"])


@needs_codegraph
def test_dependents_and_tests_of_the_event_include_order_and_its_tests(graph):
    deps = agent.dependents(ctx(graph), "OrderStartedDomainEvent")
    assert {"src/Ordering.Domain/AggregatesModel/OrderAggregate/Order.cs",
            "src/Ordering.API/Application/DomainEventHandlers/" + HANDLER + ".cs"} <= {d["file"] for d in deps["dependents"]}
    tests = agent.covering_tests(ctx(graph), "OrderStartedDomainEvent")
    assert any("OrderAggregateTest" in t["name"] for t in tests["tests"]) and all(t["is_test"] for t in tests["tests"])


@needs_codegraph
def test_ambiguous_names_return_candidates_and_types_win_over_namesakes(graph):
    out = agent.uses(ctx(graph), "Order")
    assert "candidates" in out and len(out["candidates"]) > 1
    assert agent.dependents(ctx(graph), "Buyer")["symbol"]["file"] == BUYER_FILE


@needs_codegraph
def test_package_info_gives_publisher_consumers_and_pins(graph):
    out = agent.package_info(ctx(graph), "eShop.Catalog.Contracts")
    assert out["publisher_repo"] == "catalog"
    assert "ordering/Directory.Packages.props" in out["version_pins"]
    assert agent.package_info(ctx(graph), "Buyer")["package"] is None   # internal to ordering: no bump


@needs_codegraph
def test_read_file_numbers_lines_and_stays_inside_the_repo(graph):
    text = agent.read_file(ctx(graph), "ordering", BUYER_FILE, 5, 6)   # short file: comes back whole
    assert "   5  public class Buyer" in text and "lines 1-49 of 49" in text
    for bad in ("../../../.env", "/etc/passwd", "../catalog/README.md"):
        assert agent.read_file(ctx(graph), "ordering", bad).startswith("No file")


@needs_codegraph
def test_list_files_skips_build_output(graph):
    out = agent.list_files(ctx(graph), "ordering", ".cs")
    assert out["count"] and not any(part in {"bin", "obj", "artifacts"} for f in out["files"] for part in f.split("/"))


@needs_codegraph
def test_budget_makes_tools_stop_and_ask_for_the_answer(graph):
    c = ctx(graph, max_tool_calls=1)
    assert "matches" in agent.find_symbol(c, "Buyer")
    assert "budget" in agent.find_symbol(c, "Buyer")


@needs_codegraph
def test_graph_notes_show_where_the_event_data_goes(graph):
    notes = agent.graph_notes(graph, "Ordering.Domain|T:eShop.Ordering.Domain.Events.OrderStartedDomainEvent")
    assert "internal to its repo" in notes and "no package bump" in notes
    assert "created by: Order.AddOrderStartedDomainEvent" in notes
    assert "read by: " + HANDLER + ".Handle" in notes
    passed = next(line for line in notes.splitlines() if "fields are passed into" in line)
    assert "UserId, UserName -> new Buyer(...) (" + BUYER_FILE + ")" in passed
    assert "Order -> new OrderStatusChangedToSubmittedIntegrationEvent(...)" in passed
    assert "UserName -> new OrderStatusChanged" not in passed and "stored with EF Core" not in notes


@needs_codegraph
def test_graph_notes_say_where_an_entity_is_stored(graph):
    notes = agent.graph_notes(graph, "Ordering.Domain|T:eShop.Ordering.Domain.AggregatesModel.BuyerAggregate.Buyer")
    stored = next(line for line in notes.splitlines() if "stored with EF Core" in line)
    assert "BuyerEntityTypeConfiguration (src/Ordering.Infrastructure/EntityConfigurations/" in stored
    assert "new EF migration in src/Ordering.Infrastructure/Migrations/" in stored


@needs_codegraph
def test_graph_notes_flag_types_that_ship_in_a_package(graph):
    notes = agent.graph_notes(graph, "Catalog.Contracts|T:eShop.Catalog.Contracts.IntegrationEvents.OrderStockConfirmedIntegrationEvent")
    assert "ships in NuGet package eShop.Catalog.Contracts" in notes
    assert "OrderStockConfirmedIntegrationEventHandler.Handle" in notes


@needs_codegraph
def test_notes_are_attached_once_per_type(graph):
    c = ctx(graph)
    first = agent.find_symbol(c, "OrderStartedDomainEvent")
    assert "graph_notes" in first
    read = agent.read_file(c, "ordering", EVENT_FILE)
    assert "Graph notes" not in read                       # already shown by find_symbol
    buyer = agent.read_file(c, "ordering", BUYER_FILE, 1, 3)  # above the class: notes still come with the file
    assert "Graph notes" in buyer and "BuyerAggregate.Buyer (class" in buyer


@needs_codegraph
def test_repeated_identical_call_is_not_run_again(graph):
    c = ctx(graph)
    assert "public class Buyer" in agent.read_file(c, "ordering", BUYER_FILE, 1, 10)
    again = agent.read_file(c, "ordering", BUYER_FILE, 1, 10)
    assert again.startswith("You already made this exact call (call 1)")
    assert "public class Buyer" in agent.read_file(c, "ordering", BUYER_FILE, 1, 11)   # different args run


@needs_codegraph
def test_long_files_are_read_in_wide_windows(graph):
    path = "src/Ordering.Infrastructure/Migrations/20230925222426_Initial.cs"
    text = agent.read_file(ctx(graph), "ordering", path, 40, 80)
    assert "(lines 40-189 of" in text and "more lines (read_file with start_line=190)" in text


def test_search_code_records_the_chunks_it_showed():
    c = SimpleNamespace(deps=agent.Deps(graph=None, retriever=lambda q, n, repo: [HIT]))
    out = agent.search_code(c, "buyer phone", k=99)
    assert out[0]["file"] == EVENT_FILE and HIT.chunk_id in c.deps.seen_chunks


# ------------------------------------------------------------------ fairness

@needs_codegraph
def test_a_and_b_send_the_model_the_same_shared_instructions(graph, tmp_path, monkeypatch):
    """Fairness: A and B differ only in how they find code, so the shared part of what each sends must match."""
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path)
    sent = {}

    def capture(name):
        def fn(messages, info: AgentInfo) -> ModelResponse:
            sent[name] = info.instructions
            return ModelResponse(parts=[TextPart("stop")])
        return FunctionModel(fn, model_name=name)

    rag_baseline.run("x", model=capture("a"), retriever=lambda q, n: [])
    agent.run("x", model=capture("b"), graph=graph, retriever=lambda q, n, repo: [])
    shared = BASE_INSTRUCTIONS + "\n" + rag_baseline.system_overview(json.loads(CODEGRAPH_JSON.read_text()))
    assert sent["a"].startswith(shared) and sent["b"].startswith(shared)
    assert sent["a"][len(shared):].strip() == rag_baseline.RAG_INSTRUCTIONS.strip()


# ------------------------------------------------------------------ full runs

def scripted(info_calls):
    """A FunctionModel that makes the given tool calls on its first turn, then returns a plan."""
    plan = {"summary": "Store phone and email on Buyer.",
            "files_to_change": [{"repo": "ordering", "file": BUYER_FILE, "change": "Add Phone and Email with validation."},
                                {"repo": "ordering", "file": EVENT_FILE, "change": "Add Phone and Email to OrderStartedDomainEvent."}],
            "workflow": [{"order": 1, "repo": "ordering", "action": "Edit Buyer and its EF mapping, add a migration.",
                          "files": [BUYER_FILE, EVENT_FILE], "package_bumps": []}],
            "breakpoints": [{"repo": "ordering", "file": ORDER_FILE, "symbol": "Order",
                             "kind": "compile", "reason": "Constructs the event without the new parameters.", "covering_tests": []},
                            {"repo": "ordering", "file": "tests/Ordering.UnitTests/Domain/OrderAggregateTest.cs",
                             "symbol": "OrderAggregateTest", "kind": "compile", "reason": "Constructs the event too.",
                             "covering_tests": []}],
            "assumptions": []}

    def fn(messages, info: AgentInfo) -> ModelResponse:
        if len(messages) == 1:
            return ModelResponse(parts=[ToolCallPart(name, args, tool_call_id=f"c{i}") for i, (name, args) in enumerate(info_calls)])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, plan, tool_call_id="out")])
    return FunctionModel(fn, model_name="scripted")


@needs_codegraph
def test_run_logs_tool_calls_and_saves_an_agent_record(graph, tmp_path, monkeypatch):
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path)
    model = scripted([("search_code", {"query": "buyer phone"}), ("uses", {"symbol": HANDLER})])

    record = agent.run("Add buyer phone and email", model=model, graph=graph, retriever=lambda q, n, repo: [HIT])

    assert record.error is None and record.approach == "agent"
    assert [c["tool"] for c in record.tool_log] == ["search_code", "uses"] and record.tool_calls == 2
    assert "Buyer.Buyer(string, string)" in record.tool_log[1]["result"]
    assert record.retrieved[0]["file"] == EVENT_FILE
    assert record.unknown_files == [] and record.plan["files_to_change"][0]["file"] == BUYER_FILE
    saved = json.loads((tmp_path / record.saved_to.split("/")[-1]).read_text())
    assert saved["approach"] == "agent" and saved["tool_log"] == record.tool_log


@needs_codegraph
def test_run_with_testmodel_survives_every_tool_and_the_budget(graph, tmp_path, monkeypatch):
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path)
    record = agent.run("Rename OrderId", model=TestModel(), graph=graph, max_tool_calls=3,
                       retriever=lambda q, n, repo: [HIT])
    assert record.error is None
    assert {c["tool"] for c in record.tool_log} == {t.__name__ for t in agent.TOOLS}
    assert sum("budget" in c["result"] for c in record.tool_log) == len(agent.TOOLS) - 3


@needs_codegraph
def test_run_records_an_error_instead_of_raising(graph, tmp_path, monkeypatch):
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path)
    model = FunctionModel(lambda m, i: ModelResponse(parts=[TextPart("no plan")]), model_name="broken")
    record = agent.run("x", model=model, graph=graph, retriever=lambda q, n, repo: [])
    assert record.error and record.plan is None and record.saved_to


@needs_codegraph
def test_answer_without_an_impact_check_is_sent_back_once(graph, tmp_path, monkeypatch):
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path)
    model = scripted([("read_file", {"repo": "ordering", "path": BUYER_FILE})])
    record = agent.run("Add buyer phone and email", model=model, graph=graph, retriever=lambda q, n, repo: [])
    assert record.error is None and record.requests == 3    # tools, answer (sent back), answer again (accepted)


@needs_codegraph
def test_answer_after_dependents_is_accepted_first_time(graph, tmp_path, monkeypatch):
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path)
    model = scripted([("dependents", {"symbol": "Buyer"})])
    record = agent.run("Add buyer phone and email", model=model, graph=graph, retriever=lambda q, n, repo: [])
    assert record.error is None and record.requests == 2


@needs_codegraph
def test_b_uses_the_agent_model_not_the_baseline_model(graph, tmp_path, monkeypatch):
    """D-27: B runs on OPENAI_AGENT_MODEL; A stays on OPENAI_MODEL."""
    from cda.config import Settings
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(agent, "get_settings", lambda: Settings("key", "small-model", "big-model", "emb", tmp_path))
    used = {}

    class Stub:
        def run_sync(self, *a, **kw):
            raise RuntimeError("stop before any network call")

    def fake_build(model, doc, max_tool_calls):
        used["model"], used["budget"] = model, max_tool_calls
        return Stub()

    monkeypatch.setattr(agent, "build_agent", fake_build)
    record = agent.run("x", graph=graph, retriever=lambda q, n, repo: [])
    assert used == {"model": "openai:big-model", "budget": 12}
    assert record.model == "openai:big-model"
