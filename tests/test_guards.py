"""The answer checks A and B share (cda/guards.py): paths and package bumps. No OpenAI."""
import pytest
from pydantic_ai import ModelRetry
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from cda import agent, guards, rag_baseline, runs
from cda.ingest import CODEGRAPH_JSON
from cda.schema import ImpactPlan

DOC = {"projects": [
    {"repo": "catalog", "path": "src/Catalog.Contracts/Catalog.Contracts.csproj", "package_id": "eShop.Catalog.Contracts"},
    {"repo": "ordering", "path": "src/Ordering.Contracts/Ordering.Contracts.csproj", "package_id": "eShop.Ordering.Contracts"},
    {"repo": "ordering", "path": "src/Ordering.API/Ordering.API.csproj", "package_id": None}]}
EVENT = "src/Catalog.Contracts/IntegrationEvents/OrderStockConfirmedIntegrationEvent.cs"
HANDLER = "src/Ordering.API/Application/IntegrationEvents/EventHandling/Handler.cs"
EXISTING = {("catalog", EVENT), ("ordering", HANDLER)}


@pytest.fixture(autouse=True)
def fake_repos(monkeypatch):
    monkeypatch.setattr(guards, "known_file", lambda repo, file: (repo, file) in EXISTING)


def plan(files=(), bumps=(), breakpoints=(), step_files=()):
    return ImpactPlan.model_validate({
        "summary": "", "assumptions": [],
        "files_to_change": [{"repo": r, "file": f, "change": "", "new_file": n} for r, f, n in files],
        "workflow": [{"order": 1, "repo": "catalog", "action": "", "files": list(step_files),
                      "package_bumps": [{"package": b, "from_version": "1.0.0", "to_version": "1.0.1"} for b in bumps]}],
        "breakpoints": [{"repo": r, "file": f, "symbol": "X", "kind": "compile", "reason": ""} for r, f in breakpoints]})


def test_invented_paths_are_flagged_but_new_files_are_allowed():
    c = guards.AnswerChecks(DOC)
    problems = c.path_problems(plan(files=[("ordering", "src/Made/Up.cs", False), ("ordering", "src/New.cs", True)],
                                    breakpoints=[("ordering", "src/New.cs")]))
    assert len(problems) == 2
    assert "src/Made/Up.cs does not exist" in problems[0] and "new_file" in problems[0]
    assert "breakpoint" in problems[1]          # a file that does not exist yet cannot break


def test_a_workflow_file_may_be_a_new_file_from_files_to_change():
    c = guards.AnswerChecks(DOC)
    ok = plan(files=[("catalog", "src/Catalog.API/New.cs", True)], step_files=["src/Catalog.API/New.cs"])
    bad = plan(step_files=["src/Catalog.API/Other.cs"])
    assert c.path_problems(ok) == [] and len(c.path_problems(bad)) == 1


def test_contract_change_without_a_bump_is_flagged():
    c = guards.AnswerChecks(DOC)
    problems = c.bump_problems(plan(files=[("catalog", EVENT, False)]))
    assert len(problems) == 1 and "eShop.Catalog.Contracts" in problems[0] and "not bumped" in problems[0]
    assert c.bump_problems(plan(files=[("catalog", EVENT, False)], bumps=["eShop.Catalog.Contracts"])) == []


def test_bump_without_a_contract_change_or_of_an_unknown_package_is_flagged():
    c = guards.AnswerChecks(DOC)
    only_csproj = plan(files=[("ordering", HANDLER, False), ("ordering", "src/Ordering.Contracts/Ordering.Contracts.csproj", False)],
                       bumps=["eShop.Ordering.Contracts", "eShop.EventBus"])
    problems = c.bump_problems(only_csproj)
    assert len(problems) == 2
    assert problems[0].startswith("eShop.EventBus is not published")
    assert "no file in its project (ordering/src/Ordering.Contracts)" in problems[1]


def test_each_check_sends_the_plan_back_once_in_one_message():
    c = guards.AnswerChecks(DOC)
    bad = plan(files=[("catalog", EVENT, False), ("ordering", "src/Made/Up.cs", False)])
    with pytest.raises(ModelRetry) as e:
        c(bad)
    assert "Made/Up.cs" in str(e.value) and "eShop.Catalog.Contracts" in str(e.value)
    assert c(bad) is bad                         # both checks already used: accepted as it is
    assert len(c.sent) == 1


# ------------------------------------------------------------------ A and B get the same checks

needs_codegraph = pytest.mark.skipif(not CODEGRAPH_JSON.exists(), reason="run python -m cda.ingest first")

BAD_PLAN = {"summary": "", "assumptions": [], "breakpoints": [],
            "files_to_change": [{"repo": "ordering", "file": HANDLER, "change": ""},
                                {"repo": "ordering", "file": "src/Made/Up.cs", "change": ""}],
            "workflow": [{"order": 1, "repo": "ordering", "action": "", "files": [], "package_bumps": []}]}


def answering(plan_dict, first_tools=()):
    def fn(messages, info: AgentInfo) -> ModelResponse:
        if first_tools and len(messages) == 1:
            return ModelResponse(parts=[ToolCallPart(n, a, tool_call_id=f"t{i}") for i, (n, a) in enumerate(first_tools)])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, plan_dict, tool_call_id=f"o{len(messages)}")])
    return FunctionModel(fn, model_name="fake")


@needs_codegraph
def test_a_and_b_send_back_the_same_plan_with_the_same_message(tmp_path, monkeypatch):
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path)
    a = rag_baseline.run("x", model=answering(BAD_PLAN), retriever=lambda q, n: [])
    b = agent.run("x", model=answering(BAD_PLAN, [("dependents", {"symbol": "Buyer"})]),
                  retriever=lambda q, n, repo: [])
    assert a.error is None and b.error is None
    assert a.checks_sent == b.checks_sent and len(a.checks_sent) == 1
    assert a.requests == 2 and b.requests == 3            # B: tools, answer (sent back), answer (accepted)
    assert a.unknown_files == b.unknown_files and "ordering/src/Made/Up.cs" in a.unknown_files


# ------------------------------------------------------------------ B only: checks 3 and 4 use the graph

ORDER = "src/Ordering.Domain/AggregatesModel/OrderAggregate/Order.cs"
STARTED = "src/Ordering.Domain/Events/OrderStartedDomainEvent.cs"
ORDER_TEST = "tests/Ordering.UnitTests/Domain/OrderAggregateTest.cs"


@pytest.fixture(scope="module")
def graph_checks():
    import json
    from cda.graph import CodeGraph
    if not CODEGRAPH_JSON.exists():
        pytest.skip("run python -m cda.ingest first")
    return lambda: guards.AnswerChecks(json.loads(CODEGRAPH_JSON.read_text()), CodeGraph.load(CODEGRAPH_JSON))


def ordering_plan(change, breakpoints=()):
    return ImpactPlan.model_validate({
        "summary": "", "assumptions": [], "workflow": [],
        "files_to_change": [{"repo": "ordering", "file": STARTED, "change": change}],
        "breakpoints": [{"repo": r, "file": f, "symbol": "X", "kind": "compile", "reason": ""} for r, f in breakpoints]})


def test_code_that_constructs_a_changed_type_is_suggested(graph_checks):
    missed = graph_checks().missed_impact(ordering_plan("Add Phone and Email to OrderStartedDomainEvent."))
    assert {("ordering", ORDER), ("ordering", ORDER_TEST)} <= set(missed)
    assert all(kind == "creates" for _, kind in missed.values())        # not every file that mentions the type


def test_files_already_in_the_plan_and_unnamed_symbols_are_not_suggested(graph_checks):
    c = graph_checks()
    assert c.missed_impact(ordering_plan("Add Phone and Email.")) == {}  # the sentence names no symbol of the file
    named = ordering_plan("Add Phone and Email to OrderStartedDomainEvent.",
                          [("ordering", ORDER), ("ordering", ORDER_TEST)])
    assert c.missed_impact(named) == {} and c.impact_problems(named) == []


def test_a_rename_follows_every_reference(graph_checks):
    c = graph_checks()
    plain = set(c.missed_impact(ordering_plan("Add Phone and Email to OrderStartedDomainEvent.")))
    renamed = set(c.missed_impact(ordering_plan("Rename OrderStartedDomainEvent to OrderPlacedDomainEvent.")))
    assert plain < renamed                                              # the handler that only uses the type is added


def test_a_breakpoint_with_no_dependency_path_is_flagged(graph_checks):
    c = graph_checks()
    plan = ordering_plan("Add Phone and Email to OrderStartedDomainEvent.",
                         [("ordering", ORDER), ("catalog", "src/Catalog.API/Apis/CatalogApi.cs")])
    problems = c.unsupported_breakpoints(plan)
    assert len(problems) == 1 and "catalog/src/Catalog.API/Apis/CatalogApi.cs" in problems[0]


def test_a_gets_no_graph_checks():
    c = guards.AnswerChecks(DOC)                                        # A: no graph
    plan = ordering_plan("Add Phone and Email to OrderStartedDomainEvent.", [("catalog", "src/Unrelated.cs")])
    with pytest.raises(ModelRetry) as e:
        c(plan)                                                         # only the path check fires
    assert "no dependency" not in str(e.value) and "use code your plan changes" not in str(e.value)
