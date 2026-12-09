from pathlib import Path

import pytest

from cda.graph import CodeGraph, _route_matches

CODEGRAPH_JSON = Path(__file__).resolve().parent.parent / "data" / "index" / "codegraph.json"


def sym(id, kind="method", container=None, is_test=False, repo="r"):
    return {"id": id, "kind": kind, "name": id.split(".")[-1], "display": id, "assembly": id.split("|")[0],
            "repo": repo, "file": "f.cs", "start_line": 1, "end_line": 2, "container": container,
            "is_test": is_test, "accessibility": "public", "generated": False}


def edge(s, t, kind="calls"):
    return {"source": s, "target": t, "kind": kind, "count": 1}


@pytest.fixture
def graph():
    # Contracts.Event.Id  <-accesses-  Svc.Handler.Handle  ;  Test.T1 -calls-> Svc.Helper -calls-> Svc.Impl.Run
    # Svc.Impl.Run -implements-> Svc.IRunner.Run  <-calls- Svc.Caller.Go  <-calls- Test.T2
    # Test.T3 sends GET /api/items/5 -> endpoint -> Svc.Api.GetItem
    symbols = [
        sym("C|T:Event", "record", repo="contracts"), sym("C|P:Event.Id", "property", "C|T:Event", repo="contracts"),
        sym("S|M:Handler.Handle"), sym("S|M:Helper"), sym("S|M:Impl.Run"), sym("S|M:IRunner.Run"),
        sym("S|M:Caller.Go"), sym("S|M:Api.GetItem"),
        sym("T|M:Test.T1", is_test=True), sym("T|M:Test.T2", is_test=True), sym("T|M:Test.T3", is_test=True),
        sym("T|M:Test.Unrelated", is_test=True), sym("T|M:Test.UsesEventType", is_test=True),
    ]
    edges = [
        edge("S|M:Handler.Handle", "C|P:Event.Id", "accesses"),
        edge("T|M:Test.T1", "S|M:Helper"), edge("S|M:Helper", "S|M:Impl.Run"),
        edge("S|M:Impl.Run", "S|M:IRunner.Run", "implements"),
        edge("S|M:Caller.Go", "S|M:IRunner.Run"), edge("T|M:Test.T2", "S|M:Caller.Go"),
        edge("T|M:Test.UsesEventType", "C|T:Event", "uses_type"),
    ]
    endpoints = [{"id": "S|GET /api/items/{id:int}|GetItem", "http_method": "GET", "route": "/api/items/{id:int}",
                  "handler": "S|M:Api.GetItem", "assembly": "S", "repo": "r", "file": "f.cs", "line": 1}]
    calls = [{"caller": "T|M:Test.T3", "http_method": "GET", "url": "/api/items/5?x=1", "repo": "r", "file": "t.cs", "line": 1}]
    projects = [{"assembly": "C", "repo": "contracts", "path": "C.csproj", "is_test": False, "package_id": "Pkg.C",
                 "package_version": "1.0.0", "project_refs": [], "package_refs": [], "compile_errors": 0},
                {"assembly": "S", "repo": "r", "path": "S.csproj", "is_test": False, "package_id": None,
                 "package_version": None, "project_refs": [], "compile_errors": 0,
                 "package_refs": [{"id": "pkg.c", "version": "1.0.0", "assembly": "C"}]}]
    return CodeGraph({"repos": [], "projects": projects, "symbols": symbols, "edges": edges,
                      "endpoints": endpoints, "test_http_calls": calls, "chunks": []})


def test_direct_dependent_is_depth_one(graph):
    hits = graph.dependents("C|P:Event.Id")
    assert hits["S|M:Handler.Handle"].depth == 1
    assert hits["S|M:Handler.Handle"].kind == "accesses"


def test_member_change_reaches_users_of_the_type(graph):
    hits = graph.dependents("C|P:Event.Id")
    assert hits["C|T:Event"].kind == "member_of"
    assert "T|M:Test.UsesEventType" in hits
    assert "T|M:Test.UsesEventType" not in graph.dependents("C|P:Event.Id", include_container=False)


def test_type_change_includes_its_members(graph):
    assert "S|M:Handler.Handle" in graph.dependents("C|T:Event")


def test_transitive_test_coverage(graph):
    assert [h.id for h in graph.covering_tests("S|M:Impl.Run")][:1] == ["T|M:Test.T1"]


def test_virtual_dispatch_reaches_interface_callers(graph):
    tests = {h.id for h in graph.covering_tests("S|M:Impl.Run")}
    assert tests == {"T|M:Test.T1", "T|M:Test.T2"}


def test_http_call_links_test_to_endpoint_handler(graph):
    assert graph.unmatched_http_calls == []
    assert {h.id for h in graph.covering_tests("S|M:Api.GetItem")} == {"T|M:Test.T3"}


def test_path_explains_the_chain(graph):
    hits = graph.dependents("S|M:Impl.Run")
    assert graph.path("T|M:Test.T2", hits) == ["T|M:Test.T2", "S|M:Caller.Go", "S|M:IRunner.Run", "S|M:Impl.Run"]


def test_packages(graph):
    assert graph.publisher_of("pkg.c")["assembly"] == "C"
    assert graph.consumers_of("Pkg.C") == [{"repo": "r", "project": "S", "version": "1.0.0", "is_test": False}]
    assert graph.package_of("C|P:Event.Id") == "Pkg.C"


@pytest.mark.parametrize("route,url,expected", [
    ("/api/catalog/items/{id:int}", "api/catalog/items/1", True),
    ("/api/catalog/items/{id:int}", "/api/catalog/items/by", False),          # :int constraint
    ("/api/catalog/items/{id:int}", "/api/catalog/items/{x}", True),          # interpolated test URL
    ("/api/catalog/items/type/{typeId}/brand/{brandId?}", "/api/catalog/items/type/1/brand", True),
    ("/api/catalog/items/type/{typeId}/brand/{brandId?}", "/api/catalog/items/type/1/brand/2", True),
    ("/api/orders", "api/orders", True),
    ("/api/orders", "api/orders/cancel", False),
])
def test_route_matching(route, url, expected):
    segments = [s for s in url.split("?")[0].strip("/").lower().split("/") if s]
    assert _route_matches(route, segments) is expected


@pytest.mark.skipif(not CODEGRAPH_JSON.exists(), reason="run python -m cda.ingest first")
def test_real_graph_predicts_the_known_breaking_change():
    """Renaming OrderStockConfirmedIntegrationEvent.OrderId broke Ordering's handler (compile) and the
    contracts snapshot test (verified by building the repos). The graph must predict both."""
    g = CodeGraph.load(CODEGRAPH_JSON)
    changed = g.find("OrderStockConfirmedIntegrationEvent.OrderId", kinds={"property"})[0]
    hits = g.dependents(changed)
    handler = [h for h in hits.values() if h.id.endswith("OrderStockConfirmedIntegrationEventHandler.Handle"
                                                         "(eShop.Catalog.Contracts.IntegrationEvents.OrderStockConfirmedIntegrationEvent)")]
    assert handler and handler[0].depth == 1 and g.repo_of(handler[0].id) == "ordering"
    tests = {h.id.split("|")[1] for h in g.covering_tests(changed)}
    assert any("ContractSurfaceTests.Public_surface_matches_approved_snapshot" in t for t in tests)
    assert g.unmatched_http_calls == []


def test_flows_to_is_data_flow_not_a_dependency(graph):
    # Event.Id is passed into Svc.Store.Save: flows_from reports it, but dependents() does not walk it.
    graph.g.add_node("S|M:Store.Save", type="symbol", **sym("S|M:Store.Save"))
    graph.g.add_edge("C|P:Event.Id", "S|M:Store.Save", kind="flows_to", count=1)
    assert graph.flows_from("C|T:Event") == {"S|M:Store.Save": ["C|P:Event.Id"]}
    assert "C|P:Event.Id" not in graph.dependents("S|M:Store.Save")


@pytest.mark.skipif(not CODEGRAPH_JSON.exists(), reason="run python -m cda.ingest first")
def test_real_graph_records_which_event_fields_reach_the_buyer():
    g = CodeGraph.load(CODEGRAPH_JSON)
    event = "Ordering.Domain|T:eShop.Ordering.Domain.Events.OrderStartedDomainEvent"
    ctor = "Ordering.Domain|M:eShop.Ordering.Domain.AggregatesModel.BuyerAggregate.Buyer.#ctor(System.String,System.String)"
    flows = g.flows_from(event)
    assert sorted(m.rsplit(".", 1)[-1] for m in flows[ctor]) == ["UserId", "UserName"]
    submitted = next(t for t in flows if "OrderStatusChangedToSubmittedIntegrationEvent.#ctor" in t)
    assert [m.rsplit(".", 1)[-1] for m in flows[submitted]] == ["Order"]   # not UserId/UserName


def test_symbols_are_looked_up_by_file_and_back(graph):
    in_file = graph.symbols_in_file("r", "f.cs")
    assert "S|M:Handler.Handle" in in_file and graph.symbols_in_file("r", "missing.cs") == []
    assert graph.file_of("S|M:Handler.Handle") == ("r", "f.cs")
    assert graph.file_of(next(iter(graph.endpoints))) is None          # endpoints are not declared in a file
