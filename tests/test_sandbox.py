"""Sandbox logic without Docker or dotnet: cases, workspace preparation, output parsing, the container's flags,
and the orchestration with fake tiers."""
import shutil
from pathlib import Path

import pytest

from cda import sandbox
from cda.config import ROOT

CASE_DIR = ROOT / "evals" / "cases" / "rename-orderid"
needs_fixtures = pytest.mark.skipif(not (sandbox.FIXTURES / "repos" / "catalog.bundle").exists() or not shutil.which("git"),
                                    reason="needs fixtures/ and git")

TRX = """<?xml version="1.0" encoding="utf-8"?>
<TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010">
  <Results>
    <UnitTestResult testName="eShop.Contracts.Tests.ContractSurfaceTests.Public_surface_matches_approved_snapshot(packageId: &quot;eShop.Catalog.Contracts&quot;)" outcome="Failed">
      <Output><ErrorInfo><Message>Assert.Equal() Failure: Strings differ</Message></ErrorInfo></Output>
    </UnitTestResult>
    <UnitTestResult testName="eShop.Contracts.Tests.RoundTripTests.Event_survives_json_round_trip(eventName: &quot;X&quot;)" outcome="Passed" />
    <UnitTestResult testName="eShop.Contracts.Tests.RoundTripTests.Other" outcome="Passed" />
  </Results>
</TestRun>
"""

BUILD_OUTPUT = """\
/work/repos/ordering/src/Ordering.API/Application/IntegrationEvents/EventHandling/OrderStockConfirmedIntegrationEventHandler.cs(12,72): error CS1061: 'OrderStockConfirmedIntegrationEvent' does not contain a definition for 'OrderId' [/work/repos/ordering/src/Ordering.API/Ordering.API.csproj]
    0 Warning(s)
    1 Error(s)
/work/repos/ordering/src/Ordering.API/Application/IntegrationEvents/EventHandling/OrderStockConfirmedIntegrationEventHandler.cs(12,72): error CS1061: 'OrderStockConfirmedIntegrationEvent' does not contain a definition for 'OrderId' [/work/repos/ordering/src/Ordering.API/Ordering.API.csproj]
/work/repos/ordering/tests/Ordering.UnitTests/Ordering.UnitTests.csproj : error NU1101: Unable to find package eShop.Catalog.Contracts. [/work/repos/ordering/ordering.slnx]
CSC : warning CS8032: not an error
"""


def test_load_case_reads_releases_and_patches():
    case = sandbox.load_case(CASE_DIR)
    assert case.id == "rename-orderid"
    assert case.releases == {"eShop.Catalog.Contracts": "1.0.1"}
    assert set(case.core) == {"catalog"} and set(case.fix) == {"ordering", "contracts"}


def test_load_case_rejects_patch_not_named_after_a_repo(tmp_path):
    (tmp_path / "core").mkdir()
    (tmp_path / "case.json").write_text('{"id": "x", "request": "r"}')
    (tmp_path / "core" / "basket.patch").write_text("")
    with pytest.raises(ValueError, match="basket"):
        sandbox.load_case(tmp_path)


def test_parse_compile_errors_maps_paths_and_dedupes():
    errors = sandbox.parse_compile_errors(BUILD_OUTPUT, ["/work/repos/"])
    assert [(e["repo"], e["code"]) for e in errors] == [("ordering", "CS1061"), ("ordering", "NU1101")]
    first = errors[0]
    assert first["file"] == "src/Ordering.API/Application/IntegrationEvents/EventHandling/OrderStockConfirmedIntegrationEventHandler.cs"
    assert first["line"] == 12 and first["project"] == "src/Ordering.API/Ordering.API.csproj"
    assert errors[1]["line"] is None and errors[1]["file"] == "tests/Ordering.UnitTests/Ordering.UnitTests.csproj"


def test_parse_trx_counts_and_names_failures(tmp_path):
    path = tmp_path / "r.trx"
    path.write_text(TRX)
    report = sandbox.parse_trx(path)
    assert report["total"] == 3 and report["passed"] == 2
    assert report["failed"][0]["method"] == "ContractSurfaceTests.Public_surface_matches_approved_snapshot"
    assert "Strings differ" in report["failed"][0]["message"]


def test_container_is_offline_unprivileged_and_limited(tmp_path):
    cmd = sandbox.container_command("c", tmp_path / "work", tmp_path / "cache")
    joined = " ".join(cmd)
    for flag in ("--network none", "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges",
                 "--pids-limit", "--memory", "--cpus", "--user"):
        assert flag in joined
    assert "--user 0" not in joined
    assert "--network" not in " ".join(sandbox.container_command("c", tmp_path, tmp_path, network=True))
    assert not any("OPENAI" in part for part in cmd)


@needs_fixtures
@pytest.mark.parametrize("phase, expected", [
    ("core", {"catalog/src/Catalog.Contracts/IntegrationEvents/OrderStockConfirmedIntegrationEvent.cs",
              "catalog/src/Catalog.Contracts/Catalog.Contracts.csproj",
              "ordering/Directory.Packages.props", "contracts/Directory.Packages.props"}),
    ("full", {"catalog/src/Catalog.Contracts/IntegrationEvents/OrderStockConfirmedIntegrationEvent.cs",
              "catalog/src/Catalog.Contracts/Catalog.Contracts.csproj",
              "ordering/Directory.Packages.props", "contracts/Directory.Packages.props",
              "ordering/src/Ordering.API/Application/IntegrationEvents/EventHandling/OrderStockConfirmedIntegrationEventHandler.cs",
              "contracts/tests/Contracts.Tests/approved/eShop.Catalog.Contracts.approved.txt"}),
])
def test_prepare_workspace_applies_patches_and_release(tmp_path, phase, expected):
    case = sandbox.load_case(CASE_DIR)
    changed, releases = sandbox.prepare_workspace(case, phase, tmp_path / "w")
    assert set(changed) == expected
    assert releases == [{"package": "eShop.Catalog.Contracts", "version": "1.0.1", "publisher_repo": "catalog",
                         "project": "src/Catalog.Contracts/Catalog.Contracts.csproj",
                         "consumers": ["ordering", "contracts"]}]
    repos = tmp_path / "w" / "repos"
    assert "<Version>1.0.1</Version>" in (repos / "catalog/src/Catalog.Contracts/Catalog.Contracts.csproj").read_text()
    assert 'Include="eShop.Catalog.Contracts" Version="1.0.1"' in (repos / "ordering/Directory.Packages.props").read_text()
    assert 'Include="eShop.Ordering.Contracts" Version="1.0.0"' in (repos / "catalog/Directory.Packages.props").read_text()
    for name in sandbox.REPO_NAMES:                         # everything committed, so `git clean -X` is safe later
        assert sandbox.git(repos / name, "status", "--porcelain").strip() == ""
    handler = repos / "ordering/src/Ordering.API/Application/IntegrationEvents/EventHandling/OrderStockConfirmedIntegrationEventHandler.cs"
    assert handler.read_bytes().startswith(b"\xef\xbb\xbf")  # BOM kept


@needs_fixtures
def test_test_projects_split_by_tier(tmp_path):
    sandbox.clone_fixtures(tmp_path / "w")
    repos = tmp_path / "w" / "repos"
    tiers = {(p["project"], p["needs_docker"]) for r in sandbox.REPO_NAMES for p in sandbox.test_projects(repos / r)}
    assert tiers == {("Catalog.FunctionalTests", True), ("Ordering.FunctionalTests", True),
                     ("Ordering.UnitTests", False), ("Contracts.Tests", False)}
    contracts = sandbox.test_projects(repos / "contracts")[0]
    assert contracts["report"][0] == "--report-xunit-trx"


class FakeTier:
    """Answers dotnet commands with canned output: Ordering fails to compile, one contract test fails."""
    def __init__(self, work: Path, name: str):
        self.work, self.name, self.root, self.calls = work, name, "/work" if name == "container" else str(work), []

    def run(self, cmd, cwd, timeout=0):
        self.calls.append((cwd, cmd))
        repo = cwd.split("/")[1]
        if cmd[1] == "build" and repo == "ordering":
            return sandbox.Output(1, BUILD_OUTPUT.replace("/work", self.root), 1.0)
        if cmd[1] == "test":
            trx = cmd[cmd.index("--results-directory") + 4]
            if repo == "contracts":
                (self.work / "results" / trx).write_text(TRX)
                return sandbox.Output(2, "failed", 1.0)
            if repo == "ordering":
                return sandbox.Output(1, "not built", 1.0)
            (self.work / "results" / trx).write_text(TRX.replace('outcome="Failed"', 'outcome="Passed"'))
        return sandbox.Output(0, "ok", 1.0)


@needs_fixtures
def test_run_case_collects_ground_truth(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "WORK_DIR", tmp_path / "work")
    monkeypatch.setattr(sandbox, "CONTAINER_CACHE", tmp_path / "c")
    monkeypatch.setattr(sandbox, "HOST_CACHE", tmp_path / "h")
    tiers = {}
    result = sandbox.run_case(sandbox.load_case(CASE_DIR), "core", persist=False,
                              container=lambda w: tiers.setdefault("container", FakeTier(w, "container")),
                              host=lambda w: tiers.setdefault("host", FakeTier(w, "host")))
    assert result.error is None and not result.passed
    container_cmds = [c for _, c in tiers["container"].calls]
    assert container_cmds[0][:2] == ["dotnet", "pack"]                        # publish before consumers build
    assert all("FunctionalTests" not in " ".join(c) for c in container_cmds)  # those need Docker: host tier
    host_targets = {c[2] for _, c in tiers["host"].calls if c[1] == "build"}
    assert host_targets == {"tests/Catalog.FunctionalTests", "tests/Ordering.FunctionalTests"}

    status = {p["project"]: p["status"] for p in result.test_projects}
    assert status == {"Catalog.FunctionalTests": "passed", "Ordering.FunctionalTests": "not_built",
                      "Ordering.UnitTests": "not_built", "Contracts.Tests": "failed"}
    assert {(b["kind"], b["repo"], b.get("file") or b.get("test")) for b in result.breakpoints} == {
        ("compile", "ordering", "src/Ordering.API/Application/IntegrationEvents/EventHandling/OrderStockConfirmedIntegrationEventHandler.cs"),
        ("compile", "ordering", "tests/Ordering.UnitTests/Ordering.UnitTests.csproj"),
        ("test", "contracts", "ContractSurfaceTests.Public_surface_matches_approved_snapshot"),
    }
    assert not (tmp_path / "work").exists() or not any((tmp_path / "work").iterdir())  # workspace removed
