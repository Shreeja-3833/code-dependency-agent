"""Sandbox: apply a reference change to fresh copies of the three repos, release it, build and test. This
gives the ground truth the evals score predictions against.

    fixtures/ (bundles + feed) --clone--> data/sandbox/work/<run>/{repos,feed,results}
    apply the case's patches, bump <Version> in the publisher's csproj and the pin in each consumer's
    Directory.Packages.props, commit in each copy
    tier 1, container: pack the new package versions, build every repo, run unit and contract tests.
            Offline (--network none), non-root, read-only root, no capabilities, CPU/memory/pids/time limits,
            NuGet cache pre-filled by `warm`
    tier 2, host: the functional tests, which start Postgres through Aspire and so need the host's Docker
            (DECISIONS.md D-29). Run on the same copy after the container's build output is cleaned

A case (evals/cases/<id>/) is case.json (id, request, releases: {package: new version}) plus patches made
with `git diff` from each repo's root:
    core/<repo>.patch   the change itself
    fix/<repo>.patch    the follow-up edits that make everything build and pass again

Phases:
    core   only the change, released to consumers: what fails is the ground truth for breakpoints
    full   the change plus the fixes: everything must pass, which proves the reference change is right

Each run is saved to data/sandbox/results/<UTC time>-<case>-<phase>.json.

Usage:
    .venv/bin/python -m cda.sandbox warm                     pull the image, fill the container's NuGet cache (needs network)
    .venv/bin/python -m cda.sandbox run evals/cases/rename-orderid [--phase core|full|both] [--skip-host] [--keep]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from cda.config import ROOT

FIXTURES = ROOT / "fixtures"
SANDBOX_DIR = ROOT / "data" / "sandbox"
WORK_DIR = SANDBOX_DIR / "work"
RESULTS_DIR = SANDBOX_DIR / "results"
CONTAINER_CACHE = SANDBOX_DIR / "nuget-container"   # filled once by `warm`, mounted at /nuget
HOST_CACHE = SANDBOX_DIR / "nuget-host"             # kept apart from ~/.nuget so sandbox versions never leak into it
REPO_NAMES = ("catalog", "ordering", "contracts")
PHASES = ("core", "full")

IMAGE = os.getenv("SANDBOX_IMAGE", "mcr.microsoft.com/dotnet/sdk:11.0")
MAX_CPUS, MAX_MEMORY_GB, PIDS = 4, 6, "4096"
STEP_TIMEOUT_S = 900
LOG_TAIL = 4000
DOTNET_ENV = {"DOTNET_CLI_TELEMETRY_OPTOUT": "1", "DOTNET_NOLOGO": "1", "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1",
              "MSBUILDDISABLENODEREUSE": "1"}
# Restore's vulnerability audit asks nuget.org; offline it warns, and the repos treat warnings as errors.
NO_AUDIT = "-p:NuGetAudit=false"
FAILED_OUTCOMES = {"Failed", "Error", "Timeout", "Aborted"}


# ------------------------------------------------------------------ cases

@dataclass
class Case:
    id: str
    request: str
    releases: dict[str, str]     # package id -> version to publish
    core: dict[str, Path]        # repo -> patch
    fix: dict[str, Path]


def load_case(path: Path) -> Case:
    meta = json.loads((path / "case.json").read_text())

    def patches(sub: str) -> dict[str, Path]:
        found = {p.stem: p.resolve() for p in sorted((path / sub).glob("*.patch"))}
        if unknown := set(found) - set(REPO_NAMES):
            raise ValueError(f"{path / sub}: patches must be named after a repo ({', '.join(REPO_NAMES)}), got {sorted(unknown)}")
        return found

    return Case(id=meta["id"], request=meta["request"], releases=meta.get("releases", {}),
                core=patches("core"), fix=patches("fix"))


# ------------------------------------------------------------------ workspace

def git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", "-c", "user.name=cda-sandbox", "-c", "user.email=sandbox@localhost", *args],
                         cwd=repo, capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {repo.name}: {out.stderr.strip()}")
    return out.stdout


def _read(path: Path) -> str:
    return path.read_bytes().decode("utf-8")       # keeps a BOM and CRLF line endings as they are


def _write(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8"))


def clone_fixtures(work: Path) -> None:
    (work / "repos").mkdir(parents=True)
    (work / "results").mkdir()
    shutil.copytree(FIXTURES / "feed", work / "feed")
    for name in REPO_NAMES:
        out = subprocess.run(["git", "clone", "-q", str(FIXTURES / "repos" / f"{name}.bundle"), str(work / "repos" / name)],
                             capture_output=True, text=True)
        if out.returncode != 0:
            raise RuntimeError(f"cloning the {name} bundle failed: {out.stderr.strip()}")


def release(repos: Path, package: str, version: str) -> dict:
    """The release mechanics of AGENTS.md: bump <Version> in the publishing project and the pin in every repo
    that consumes the package. Packing happens later, inside the container."""
    publishers = [(name, csproj) for name in REPO_NAMES for csproj in sorted((repos / name / "src").glob("*/*.csproj"))
                  if f"<PackageId>{package}</PackageId>" in _read(csproj)]
    if len(publishers) != 1:
        raise ValueError(f"expected one project publishing {package}, found {len(publishers)}")
    repo, csproj = publishers[0]
    text, n = re.subn(r"<Version>[^<]*</Version>", f"<Version>{version}</Version>", _read(csproj))
    if n != 1:
        raise ValueError(f"{csproj.name}: expected one <Version> element, found {n}")
    _write(csproj, text)

    pin = re.compile(rf'(<PackageVersion\s+Include="{re.escape(package)}"\s+Version=")[^"]*(")', re.IGNORECASE)
    consumers = []
    for name in REPO_NAMES:
        props = repos / name / "Directory.Packages.props"
        text, n = pin.subn(rf"\g<1>{version}\g<2>", _read(props))
        if n:
            _write(props, text)
            consumers.append(name)
    return {"package": package, "version": version, "publisher_repo": repo,
            "project": csproj.relative_to(repos / repo).as_posix(), "consumers": consumers}


def prepare_workspace(case: Case, phase: str, work: Path) -> tuple[list[str], list[dict]]:
    """Fresh copies with the phase's patches applied and the release bumps made, committed in each copy.
    Returns the changed files as repo/path and the releases."""
    clone_fixtures(work)
    repos = work / "repos"
    base = {name: git(repos / name, "rev-parse", "HEAD").strip() for name in REPO_NAMES}
    for group in (case.core, case.fix) if phase == "full" else (case.core,):
        for repo, patch in group.items():
            git(repos / repo, "apply", "--whitespace=nowarn", str(patch))
    releases = [release(repos, package, version) for package, version in case.releases.items()]
    changed = []
    for name in REPO_NAMES:
        if git(repos / name, "status", "--porcelain").strip():
            git(repos / name, "add", "-A")
            git(repos / name, "commit", "-q", "-m", f"sandbox: {case.id} ({phase})")
        changed += [f"{name}/{f}" for f in git(repos / name, "diff", "--name-only", base[name], "HEAD").splitlines()]
    return changed, releases


def purge_our_packages(cache: Path) -> None:
    """NuGet caches by id and version, and every case publishes e.g. 1.0.1 with different content: drop eShop.*
    so each run restores them from its own feed."""
    for d in cache.glob("eshop.*"):
        shutil.rmtree(d, ignore_errors=True)


def needs_docker(csproj: Path) -> bool:
    """Aspire hosting projects start containers at test time, and their build fetches the Aspire CLI bundle from
    nuget.org: neither works in the offline container, so they are built and run on the host."""
    return "Aspire.Hosting" in _read(csproj)


def solution_projects(repo: Path) -> list[str]:
    """Repo-relative project paths listed in the repo's .slnx, in order."""
    slnx = next(repo.glob("*.slnx"))
    return re.findall(r'<Project\s+Path="([^"]+)"', _read(slnx))


def test_projects(repo: Path) -> list[dict]:
    """tests/*/*.csproj with the flags for a TRX report, and whether they need Docker (Aspire starts Postgres)."""
    out = []
    for csproj in sorted(repo.glob("tests/*/*.csproj")):
        text = _read(csproj)
        xunit = "xunit" in text.lower()
        out.append({"project": csproj.parent.name, "path": csproj.parent.relative_to(repo).as_posix(),
                    "needs_docker": needs_docker(csproj),
                    "report": ["--report-xunit-trx", "--report-xunit-trx-filename"] if xunit
                    else ["--report-trx", "--report-trx-filename"]})
    return out


# ------------------------------------------------------------------ parsing

ERROR_RE = re.compile(r"^\s*(?P<path>[^\s:][^:]*?)(?:\((?P<line>\d+),(?P<col>\d+)\))?\s*:\s*error\s+(?P<code>[A-Z]+\d+)\s*:\s*"
                      r"(?P<msg>.*?)(?:\s*\[(?P<project>[^\]]+)\])?\s*$")


def _locate(path: str, roots: list[str]) -> tuple[str | None, str]:
    """'/work/repos/ordering/src/X.cs' -> ('ordering', 'src/X.cs'); anything else is kept as it is."""
    for root in roots:
        if path.startswith(root):
            repo, _, rest = path[len(root):].partition("/")
            return repo, rest
    return None, path


def parse_compile_errors(output: str, roots: list[str]) -> list[dict]:
    """MSBuild error lines, deduplicated (MSBuild repeats them in its summary). roots: how the repos directory
    appears in paths, e.g. '/work/repos/' in the container."""
    seen, out = set(), []
    for line in output.splitlines():
        m = ERROR_RE.match(line)
        if not m:
            continue
        repo, file = _locate(m["path"].strip(), roots)
        project = _locate(m["project"], roots)[1] if m["project"] else None
        key = (repo, file, m["line"], m["code"], m["msg"], project)
        if key in seen:
            continue
        seen.add(key)
        out.append({"repo": repo, "file": file, "line": int(m["line"]) if m["line"] else None, "code": m["code"],
                    "message": m["msg"], "project": project})
    return out


TRX_NS = {"t": "http://microsoft.com/schemas/VisualStudio/TeamTest/2010"}


def short_test_name(test_name: str) -> str:
    """'eShop.Contracts.Tests.ContractSurfaceTests.Public_surface(packageId: "x")' -> 'ContractSurfaceTests.Public_surface',
    the Class.Method form ImpactPlan uses for covering tests."""
    return ".".join(test_name.split("(")[0].split(".")[-2:])


def parse_trx(path: Path) -> dict:
    results = ET.parse(path).getroot().findall(".//t:Results/t:UnitTestResult", TRX_NS)
    failed = []
    for r in results:
        if r.get("outcome") in FAILED_OUTCOMES:
            msg = r.find("t:Output/t:ErrorInfo/t:Message", TRX_NS)
            failed.append({"test": r.get("testName"), "method": short_test_name(r.get("testName", "")),
                           "message": (msg.text or "")[:500] if msg is not None else ""})
    return {"total": len(results), "passed": sum(r.get("outcome") == "Passed" for r in results), "failed": failed}


# ------------------------------------------------------------------ where commands run

@dataclass
class Output:
    exit_code: int
    text: str
    seconds: float
    timed_out: bool = False


class Tier(Protocol):
    name: str
    root: str        # the workspace path as tools inside this tier see it

    def run(self, cmd: list[str], cwd: str, timeout: int = STEP_TIMEOUT_S) -> Output: ...


def docker_ok() -> bool:
    return subprocess.run(["docker", "info"], capture_output=True).returncode == 0


def container_limits() -> tuple[str, str]:
    """CPUs and memory for the container, capped by what the Docker VM has (asking for more is an error)."""
    out = subprocess.run(["docker", "info", "--format", "{{.NCPU}} {{.MemTotal}}"], capture_output=True, text=True)
    try:
        ncpu, mem = (int(x) for x in out.stdout.split())
    except ValueError:
        return str(MAX_CPUS), f"{MAX_MEMORY_GB}g"
    gb = max(2, min(MAX_MEMORY_GB, mem // 2**30 - 1))
    return str(max(1, min(MAX_CPUS, ncpu))), f"{gb}g"


def container_command(name: str, work: Path, cache: Path, network: bool = False,
                      cpus: str = str(MAX_CPUS), memory: str = f"{MAX_MEMORY_GB}g") -> list[str]:
    cmd = ["docker", "run", "-d", "--rm", "--name", name,
           "--user", f"{os.getuid()}:{os.getgid()}",
           "--read-only", "--tmpfs", "/tmp:rw,exec,size=2g",
           "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
           "--cpus", cpus, "--memory", memory, "--pids-limit", PIDS,
           "-v", f"{work}:/work", "-v", f"{cache}:/nuget", "-w", "/work",
           "-e", "HOME=/tmp", "-e", "NUGET_PACKAGES=/nuget"]
    for key, value in DOTNET_ENV.items():
        cmd += ["-e", f"{key}={value}"]
    if not network:
        cmd += ["--network", "none"]
    return cmd + [IMAGE, "sleep", "infinity"]


class ContainerTier:
    """One long-lived container per run; each step is a `docker exec` wrapped in coreutils `timeout`."""
    name = "container"
    root = "/work"

    def __init__(self, work: Path, network: bool = False):
        self.work, self.network = work, network
        self.container = f"cda-sandbox-{uuid.uuid4().hex[:10]}"

    def start(self) -> None:
        CONTAINER_CACHE.mkdir(parents=True, exist_ok=True)
        cpus, memory = container_limits()
        out = subprocess.run(container_command(self.container, self.work, CONTAINER_CACHE, self.network, cpus, memory),
                             capture_output=True, text=True)
        if out.returncode != 0:
            raise RuntimeError(f"docker run failed: {out.stderr.strip()}")

    def run(self, cmd: list[str], cwd: str, timeout: int = STEP_TIMEOUT_S) -> Output:
        t0 = time.perf_counter()
        full = ["docker", "exec", "-w", f"/work/{cwd}", self.container, "timeout", "--kill-after=10", str(timeout), *cmd]
        try:
            out = subprocess.run(full, capture_output=True, text=True, timeout=timeout + 60)
        except subprocess.TimeoutExpired as e:
            return Output(-1, (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or ""),
                          round(time.perf_counter() - t0, 1), timed_out=True)
        return Output(out.returncode, out.stdout + out.stderr, round(time.perf_counter() - t0, 1),
                      timed_out=out.returncode in (124, 137))

    def stop(self) -> None:
        subprocess.run(["docker", "rm", "-f", self.container], capture_output=True)


class HostTier:
    """The functional tests, on this machine. The environment is stripped of the OpenAI settings."""
    name = "host"

    def __init__(self, work: Path):
        self.work = work
        self.root = str(work)

    def run(self, cmd: list[str], cwd: str, timeout: int = STEP_TIMEOUT_S) -> Output:
        HOST_CACHE.mkdir(parents=True, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith("OPENAI_")}
        env.update(DOTNET_ENV, NUGET_PACKAGES=str(HOST_CACHE))
        t0 = time.perf_counter()
        try:
            out = subprocess.run(cmd, cwd=self.work / cwd, env=env, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            text = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
            return Output(-1, text, round(time.perf_counter() - t0, 1), timed_out=True)
        return Output(out.returncode, out.stdout + out.stderr, round(time.perf_counter() - t0, 1))


# ------------------------------------------------------------------ run

@dataclass
class Step:
    tier: str
    repo: str
    action: str                  # pack, build, test
    target: str
    exit_code: int
    seconds: float
    timed_out: bool = False
    compile_errors: list[dict] = field(default_factory=list)
    tests: dict | None = None
    log_tail: str = ""           # end of the output, only when the step failed


@dataclass
class SandboxResult:
    case: str
    phase: str
    request: str
    started_at: str
    image: str
    latency_s: float = 0.0
    changed_files: list[str] = field(default_factory=list)
    releases: list[dict] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)
    test_projects: list[dict] = field(default_factory=list)  # repo, project, tier, status, total, passed
    compile_errors: list[dict] = field(default_factory=list)
    failed_tests: list[dict] = field(default_factory=list)
    breakpoints: list[dict] = field(default_factory=list)    # what the evals compare ImpactPlan.breakpoints with
    passed: bool = False
    error: str | None = None
    saved_to: str | None = None


def _step(tier: Tier, repo: str, action: str, target: str, cmd: list[str], work: Path) -> Step:
    out = tier.run(cmd, f"repos/{repo}")
    roots = [f"{tier.root}/repos/", f"{work}/repos/"]
    return Step(tier=tier.name, repo=repo, action=action, target=target, exit_code=out.exit_code,
                seconds=out.seconds, timed_out=out.timed_out, compile_errors=parse_compile_errors(out.text, roots),
                log_tail=out.text[-LOG_TAIL:] if out.exit_code != 0 else "")


def _test(tier: Tier, repo: str, project: dict, work: Path, no_build: bool) -> Step:
    trx = f"{repo}-{project['project']}.trx"
    cmd = ["dotnet", "test", "--project", project["path"], "--results-directory", f"{tier.root}/results",
           *project["report"], trx] + (["--no-build"] if no_build else [])
    step = _step(tier, repo, "test", project["project"], cmd, work)
    if (work / "results" / trx).exists():
        step.tests = parse_trx(work / "results" / trx)
    return step


def run_container_tier(tier: Tier, work: Path, result: SandboxResult) -> None:
    for rel in result.releases:
        result.steps.append(_step(tier, rel["publisher_repo"], "pack", rel["package"],
                                  ["dotnet", "pack", rel["project"], "-o", f"{tier.root}/feed", "--nologo", NO_AUDIT], work))
    for repo in REPO_NAMES:
        for path in solution_projects(work / "repos" / repo):
            if not needs_docker(work / "repos" / repo / path):
                result.steps.append(_step(tier, repo, "build", path,
                                          ["dotnet", "build", path, "--nologo", "-v", "q", NO_AUDIT], work))
        for project in test_projects(work / "repos" / repo):
            if not project["needs_docker"]:
                result.steps.append(_test(tier, repo, project, work, no_build=True))


def run_host_tier(tier: Tier, work: Path, result: SandboxResult) -> None:
    for repo in REPO_NAMES:
        for project in test_projects(work / "repos" / repo):
            if not project["needs_docker"]:
                continue
            build = _step(tier, repo, "build", project["project"],
                          ["dotnet", "build", project["path"], "--nologo", "-v", "q", NO_AUDIT], work)
            result.steps.append(build)
            if build.exit_code == 0:
                result.steps.append(_test(tier, repo, project, work, no_build=True))


def summarize(result: SandboxResult, work: Path | None, skipped_host: bool) -> None:
    seen = set()
    for step in result.steps:
        for e in step.compile_errors:
            key = (e["repo"], e["file"], e["line"], e["code"], e["project"])
            if key not in seen:
                seen.add(key)
                result.compile_errors.append(e)
    broken_repos = {e["repo"] for e in result.compile_errors}

    tests = {(s.repo, s.target): s for s in result.steps if s.action == "test"}
    builds = {(s.repo, s.target): s for s in result.steps if s.action == "build"}
    projects = [(repo, p) for repo in REPO_NAMES for p in (test_projects(work / "repos" / repo) if work and work.exists() else [])]
    for repo, p in projects:
        row = {"repo": repo, "project": p["project"], "tier": "host" if p["needs_docker"] else "container",
               "total": 0, "passed": 0}
        step = tests.get((repo, p["project"]))
        if step and step.tests:
            row.update(total=step.tests["total"], passed=step.tests["passed"],
                       status="failed" if step.tests["failed"] else "passed")
            result.failed_tests += [{"repo": repo, "project": p["project"], **f} for f in step.tests["failed"]]
        elif p["needs_docker"] and skipped_host:
            row["status"] = "skipped"
        elif (step and step.timed_out) or (builds.get((repo, p["project"])) and builds[(repo, p["project"])].timed_out):
            row["status"] = "timed_out"
        elif repo in broken_repos or (builds.get((repo, p["project"])) and builds[(repo, p["project"])].exit_code != 0):
            row["status"] = "not_built"
        else:
            row["status"] = "error"
        result.test_projects.append(row)

    files = {}
    for e in (e for e in result.compile_errors if e["repo"]):   # repo None: tooling errors, not a place in the code
        files.setdefault((e["repo"], e["file"]), set()).add(e["code"])
    result.breakpoints = [{"kind": "compile", "repo": repo, "file": file, "codes": sorted(codes)}
                          for (repo, file), codes in sorted(files.items(), key=lambda kv: (str(kv[0][0]), kv[0][1]))]
    result.breakpoints += [{"kind": "test", "repo": t["repo"], "project": t["project"], "test": t["method"]}
                           for t in {(t["repo"], t["method"]): t for t in result.failed_tests}.values()]
    not_built = {(p["repo"], p["project"]) for p in result.test_projects if p["status"] == "not_built"}
    other_failures = [s for s in result.steps if s.exit_code != 0 and not s.compile_errors and not s.tests
                      and (s.repo, s.target) not in not_built]
    result.passed = (result.error is None and not result.compile_errors and not result.failed_tests
                     and not other_failures and all(p["status"] in ("passed", "skipped") for p in result.test_projects))


def save(result: SandboxResult, run_id: str) -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    path = RESULTS_DIR / f"{run_id}.json"
    result.saved_to = str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)
    path.write_text(json.dumps(asdict(result), indent=2))


def run_case(case: Case, phase: str, skip_host: bool = False, keep: bool = False,
             container: Callable[[Path], Tier] = ContainerTier, host: Callable[[Path], Tier] = HostTier,
             persist: bool = True) -> SandboxResult:
    started = datetime.now(timezone.utc)
    t0 = time.perf_counter()
    run_id = f"{started.strftime('%Y%m%dT%H%M%S')}-{case.id}-{phase}"
    work = WORK_DIR / run_id
    result = SandboxResult(case=case.id, phase=phase, request=case.request,
                           started_at=started.isoformat(timespec="seconds"), image=IMAGE)
    try:
        result.changed_files, result.releases = prepare_workspace(case, phase, work)
        purge_our_packages(CONTAINER_CACHE)
        purge_our_packages(HOST_CACHE)
        tier = container(work)
        if hasattr(tier, "start"):
            tier.start()
        try:
            run_container_tier(tier, work, result)
        finally:
            if hasattr(tier, "stop"):
                tier.stop()
        if not skip_host:
            for name in REPO_NAMES:        # drop the container's build output (it holds /work paths)
                git(work / "repos" / name, "clean", "-fdXq")
            run_host_tier(host(work), work, result)
    except Exception as e:  # noqa: BLE001 - recorded in the result
        result.error = f"{type(e).__name__}: {e}"
    result.latency_s = round(time.perf_counter() - t0, 1)
    summarize(result, work, skip_host)
    if not keep:
        shutil.rmtree(work, ignore_errors=True)
    if persist:
        save(result, run_id)
    return result


def warm() -> None:
    """Pull the image and restore every repo once with network, so later runs can build offline."""
    if not docker_ok():
        sys.exit("Docker is not running. Start Docker Desktop and try again.")
    subprocess.run(["docker", "pull", IMAGE], check=True)
    work = WORK_DIR / f"warm-{uuid.uuid4().hex[:8]}"
    clone_fixtures(work)
    tier = ContainerTier(work, network=True)
    tier.start()
    ok = True
    try:
        for repo in REPO_NAMES:
            out = tier.run(["dotnet", "restore", f"{repo}.slnx", NO_AUDIT], f"repos/{repo}")
            ok &= out.exit_code == 0
            print(f"restore {repo:<10} {'ok' if out.exit_code == 0 else 'FAILED'}  {out.seconds}s")
            if out.exit_code != 0:
                print(out.text[-LOG_TAIL:])
    finally:
        tier.stop()
        shutil.rmtree(work, ignore_errors=True)
    if not ok:
        sys.exit("warm failed")
    print(f"NuGet cache ready: {CONTAINER_CACHE.relative_to(ROOT)}")


def print_result(r: SandboxResult) -> None:
    verdict = "PASSED" if r.passed else "FAILED"
    print(f"\n{r.case} · phase {r.phase} · {verdict} · {r.latency_s}s")
    if r.error:
        print("ERROR:", r.error)
    print("changed:", ", ".join(r.changed_files) or "nothing")
    for rel in r.releases:
        print(f"release: {rel['package']} {rel['version']} from {rel['publisher_repo']}, pinned in {', '.join(rel['consumers'])}")
    for s in r.steps:
        if s.action != "test":
            print(f"  [{s.tier}] {s.action} {s.repo}/{s.target}: exit {s.exit_code}, {s.seconds}s")
    print(f"\n{'repo':<10} {'test project':<26} {'tier':<10} {'status':<10} passed")
    for p in r.test_projects:
        print(f"{p['repo']:<10} {p['project']:<26} {p['tier']:<10} {p['status']:<10} {p['passed']}/{p['total']}")
    if r.compile_errors:
        print("\nCompile errors:")
        for e in r.compile_errors:
            print(f"  {e['repo'] or '(tooling)'}/{e['file']}:{e['line']} {e['code']} {e['message'] or e['project']}")
    if r.failed_tests:
        print("\nFailed tests:")
        for t in r.failed_tests:
            print(f"  {t['repo']} {t['method']}  {t['message'][:160]!r}")
    not_built = {(p["repo"], p["project"]) for p in r.test_projects if p["status"] == "not_built"}
    for s in r.steps:
        if s.exit_code != 0 and not s.compile_errors and not s.tests and (s.repo, s.target) not in not_built:
            print(f"\n[{s.tier}] {s.action} {s.repo}/{s.target} failed without a parsed cause; end of its output:\n{s.log_tail[-1500:]}")
    if r.saved_to:
        print(f"\nsaved: {r.saved_to}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("warm", help="pull the image and fill the container's NuGet cache (needs network)")
    run = sub.add_parser("run", help="run one case")
    run.add_argument("case", type=Path, help="a case directory, e.g. evals/cases/rename-orderid")
    run.add_argument("--phase", choices=[*PHASES, "both"], default="both")
    run.add_argument("--skip-host", action="store_true", help="skip the functional tests (tier 2)")
    run.add_argument("--keep", action="store_true", help="keep the workspace under data/sandbox/work")
    args = parser.parse_args()

    if args.command == "warm":
        warm()
        return
    if not docker_ok():
        sys.exit("Docker is not running. Start Docker Desktop and try again.")
    if not any(CONTAINER_CACHE.glob("*")):
        sys.exit("The container's NuGet cache is empty: run `python -m cda.sandbox warm` first.")
    case = load_case(args.case)
    for phase in PHASES if args.phase == "both" else (args.phase,):
        print_result(run_case(case, phase, skip_host=args.skip_host, keep=args.keep))


if __name__ == "__main__":
    main()
