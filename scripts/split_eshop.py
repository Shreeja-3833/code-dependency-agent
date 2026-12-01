"""Split dotnet/eShop into three repos wired together only through NuGet packages.

    data/feed/                 local NuGet feed (stands in for the company NuGet server)
    data/repos/catalog/        Catalog.API + Catalog.Contracts  -> publishes eShop.Catalog.Contracts
    data/repos/ordering/       Ordering.*  + Ordering.Contracts -> publishes eShop.Ordering.Contracts
    data/repos/contracts/      pulls in both contracts packages and tests them together

Catalog consumes eShop.Ordering.Contracts and Ordering consumes eShop.Catalog.Contracts.
Shared eShop infrastructure (EventBus, EventBusRabbitMQ, IntegrationEventLogEF,
ServiceDefaults) is packed once as fixed eShop.* 1.0.0 packages, like third-party libraries.

Everything under data/repos, data/feed and data/build is rebuilt from scratch from
data/upstream/eShop at UPSTREAM_SHA, so the split is reproducible.

Usage:  .venv/bin/python scripts/split_eshop.py [--force]
"""
from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
UPSTREAM = DATA / "upstream" / "eShop"
UPSTREAM_URL = "https://github.com/dotnet/eShop.git"
UPSTREAM_SHA = "f75cb1d"
REPOS = DATA / "repos"
FEED = DATA / "feed"
BUILD = DATA / "build"

PLATFORM_PROJECTS = ["EventBus", "EventBusRabbitMQ", "IntegrationEventLogEF", "eShop.ServiceDefaults"]
PLATFORM_VERSION = "1.0.0"
CONTRACTS_VERSION = "1.0.0"
OUR_PACKAGE_IDS = [f"eShop.{p}" if not p.startswith("eShop.") else p for p in PLATFORM_PROJECTS] + [
    "eShop.Catalog.Contracts",
    "eShop.Ordering.Contracts",
]

COMMIT_TRAILER = "\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"


# ---------------------------------------------------------------- helpers

def run(cmd: list[str], cwd: Path, env: dict | None = None) -> None:
    print(f"$ {' '.join(cmd)}   (in {cwd.relative_to(ROOT)})", flush=True)
    result = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
    if result.returncode != 0:
        print(result.stdout[-6000:], result.stderr[-3000:], sep="\n")
        sys.exit(f"command failed: {' '.join(cmd)}")


def copy_tree(src: Path, dst: Path) -> None:
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("bin", "obj", "artifacts"))


def edit(path: Path, *subs: tuple[str, str], count: int | None = None) -> None:
    """Apply literal substitutions; every pattern must match (count times if given)."""
    text = path.read_text(encoding="utf-8-sig")
    for old, new in subs:
        n = text.count(old)
        if n == 0 or (count is not None and n != count):
            sys.exit(f"{path}: expected {count or '>=1'} of {old!r}, found {n}")
        text = text.replace(old, new)
    path.write_text(text, encoding="utf-8")


def project_refs_to_packages(csproj: Path, names: list[str]) -> None:
    text = csproj.read_text(encoding="utf-8-sig")
    for name in names:
        pattern = rf'<ProjectReference Include="[^"]*\\{re.escape(name)}\.csproj"\s*/>'
        pkg = name if name.startswith("eShop.") else f"eShop.{name}"
        text, n = re.subn(pattern, f'<PackageReference Include="{pkg}" />', text)
        if n != 1:
            sys.exit(f"{csproj}: expected one ProjectReference to {name}, found {n}")
    csproj.write_text(text, encoding="utf-8")


def add_item_group(csproj: Path, items: str) -> None:
    text = csproj.read_text(encoding="utf-8-sig")
    text = text.replace("</Project>", f"  <ItemGroup>\n{items}  </ItemGroup>\n\n</Project>", 1)
    csproj.write_text(text, encoding="utf-8")


def move_event(src: Path, dst_dir: Path, namespace: str) -> Path:
    dst_dir.mkdir(parents=True, exist_ok=True)
    text = src.read_text(encoding="utf-8-sig")
    text, n = re.subn(r"^namespace [\w.]+;", f"namespace {namespace};", text, count=1, flags=re.M)
    if n != 1:
        sys.exit(f"{src}: no file-scoped namespace")
    dst = dst_dir / src.name.replace(" ", "")
    dst.write_text(text, encoding="utf-8")
    src.unlink()
    return dst


def check_paths_inside(repo: Path) -> None:
    """Fail if any csproj points at a file that is not inside this repo."""
    for csproj in repo.rglob("*.csproj"):
        for rel in re.findall(r'(?:ProjectReference|Compile) Include="([^"]+)"', csproj.read_text()):
            target = (csproj.parent / rel.replace("\\", "/")).resolve()
            if not target.exists() or repo.resolve() not in target.parents:
                sys.exit(f"{csproj}: reference {rel} resolves outside the repo or is missing")


# ---------------------------------------------------------------- repo scaffolding

NUGET_CONFIG = """<?xml version="1.0" encoding="utf-8"?>
<configuration>
  <packageSources>
    <clear />
    <add key="nuget" value="https://api.nuget.org/v3/index.json" />
    <!-- Local folder feed: stands in for the company NuGet server. -->
    <add key="local" value="../../feed" />
  </packageSources>
  <packageSourceMapping>
    <clear />
    <packageSource key="nuget">
      <package pattern="*" />
    </packageSource>
    <packageSource key="local">
      <package pattern="eShop.*" />
    </packageSource>
  </packageSourceMapping>
</configuration>
"""


GITIGNORE_EXTRA = "\n# Written by Aspire each time the functional tests run\ntests/**/aspire.config.json\n"


def package_versions_block(versions: dict[str, str]) -> str:
    lines = "".join(f'    <PackageVersion Include="{k}" Version="{v}" />\n' for k, v in versions.items())
    return f"  <!-- eShop packages from the local feed -->\n  <ItemGroup>\n{lines}  </ItemGroup>\n"


def scaffold_repo(repo: Path, readme: str, eshop_versions: dict[str, str], with_tests: bool = True) -> None:
    repo.mkdir(parents=True)
    for name in ["global.json", "Directory.Build.props", "Directory.Build.targets", "LICENSE", ".gitignore",
                 ".editorconfig", ".gitattributes"]:
        if (UPSTREAM / name).exists():
            shutil.copy2(UPSTREAM / name, repo / name)
    if with_tests:
        (repo / "tests").mkdir()
        shutil.copy2(UPSTREAM / "tests" / "Directory.Build.props", repo / "tests" / "Directory.Build.props")
    with open(repo / ".gitignore", "a") as gitignore:
        gitignore.write(GITIGNORE_EXTRA)
    (repo / "nuget.config").write_text(NUGET_CONFIG)
    props = (UPSTREAM / "Directory.Packages.props").read_text(encoding="utf-8-sig")
    props = props.replace("</Project>", package_versions_block(eshop_versions) + "</Project>", 1)
    (repo / "Directory.Packages.props").write_text(props, encoding="utf-8")
    (repo / "README.md").write_text(readme)


def make_solution(repo: Path, name: str) -> None:
    folders: dict[str, list[str]] = {}
    for p in sorted(repo.rglob("*.csproj")):
        rel = p.relative_to(repo).as_posix()
        folders.setdefault(rel.split("/")[0], []).append(rel)
    body = "".join(
        f'  <Folder Name="/{folder}/">\n'
        + "".join(f'    <Project Path="{rel}" />\n' for rel in projects)
        + "  </Folder>\n"
        for folder, projects in folders.items()
    )
    (repo / f"{name}.slnx").write_text(f"<Solution>\n{body}</Solution>\n")


def git_commit(repo: Path, message: str) -> None:
    run(["git", "init", "-q", "-b", "main"], repo)
    run(["git", "add", "-A"], repo)
    run(["git", "commit", "-q", "-m", message + COMMIT_TRAILER], repo)


# ---------------------------------------------------------------- steps

def ensure_upstream() -> None:
    if not UPSTREAM.exists():
        UPSTREAM.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "clone", "-q", UPSTREAM_URL, str(UPSTREAM)], ROOT)
        run(["git", "checkout", "-q", UPSTREAM_SHA], UPSTREAM)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=UPSTREAM, capture_output=True, text=True).stdout
    if not head.startswith(UPSTREAM_SHA):
        sys.exit(f"upstream eShop is at {head[:7]}, expected {UPSTREAM_SHA}")


def reset_outputs() -> None:
    for d in (REPOS, FEED, BUILD):
        shutil.rmtree(d, ignore_errors=True)
    FEED.mkdir(parents=True)
    # Packages are cached by id+version; drop stale copies of ours so the feed is the source of truth.
    cache = Path.home() / ".nuget" / "packages"
    for pkg in OUR_PACKAGE_IDS:
        shutil.rmtree(cache / pkg.lower(), ignore_errors=True)


def build_platform_packages() -> None:
    plat = BUILD / "platform"
    (plat / "src").mkdir(parents=True)
    for name in ["global.json", "Directory.Build.targets", "Directory.Packages.props"]:
        shutil.copy2(UPSTREAM / name, plat / name)
    shutil.copy2(UPSTREAM / "nuget.config", plat / "nuget.config")
    props = (UPSTREAM / "Directory.Build.props").read_text(encoding="utf-8-sig")
    props = props.replace("</Project>", f"""  <PropertyGroup>
    <PackageId Condition="!$(MSBuildProjectName.StartsWith('eShop.'))">eShop.$(MSBuildProjectName)</PackageId>
    <Version>{PLATFORM_VERSION}</Version>
    <Authors>dotnet/eShop contributors</Authors>
    <Description>eShop shared infrastructure, packed from dotnet/eShop@{UPSTREAM_SHA} (MIT).</Description>
    <!-- ServiceDefaults depends on a prerelease OpenTelemetry package, exactly as upstream does. -->
    <NoWarn>$(NoWarn);NU5104</NoWarn>
  </PropertyGroup>
</Project>""", 1)
    (plat / "Directory.Build.props").write_text(props, encoding="utf-8")
    for name in PLATFORM_PROJECTS + ["Shared"]:
        copy_tree(UPSTREAM / "src" / name, plat / "src" / name)
    for name in PLATFORM_PROJECTS:
        run(["dotnet", "pack", f"src/{name}/{name}.csproj", "-c", "Release", "-o", str(FEED), "-nologo"], plat)


def platform_versions() -> dict[str, str]:
    return {pid: PLATFORM_VERSION for pid in OUR_PACKAGE_IDS[: len(PLATFORM_PROJECTS)]}


def contracts_csproj(service: str) -> str:
    return f"""<Project Sdk="Microsoft.NET.Sdk">

  <PropertyGroup>
    <TargetFramework>net11.0</TargetFramework>
    <RootNamespace>eShop.{service}.Contracts</RootNamespace>
    <PackageId>eShop.{service}.Contracts</PackageId>
    <!-- Bump this whenever a contract changes, then update consumers' Directory.Packages.props. -->
    <Version>{CONTRACTS_VERSION}</Version>
    <Description>Integration events published by the {service} service.</Description>
    <IsPublishable>false</IsPublishable>
  </PropertyGroup>

  <ItemGroup>
    <PackageReference Include="eShop.EventBus" />
  </ItemGroup>

</Project>
"""


CONTRACTS_GLOBAL_USINGS = "global using System.Text.Json.Serialization;\nglobal using eShop.EventBus.Events;\n"


# A valid 1x1 lossless WebP (34 bytes).
PLACEHOLDER_WEBP = base64.b64decode("UklGRhoAAABXRUJQVlA4TA0AAAAvAAAAEAcQERGIiP4HAA==")


def shrink_product_pictures(pics: Path) -> None:
    """Replace the 101 product photos (~3 MB) with one tiny placeholder.

    The photos play no part in impact analysis, but every product keeps a picture file because the
    functional tests fetch /items/{id}/pic and check it is served as image/webp. Identical files are
    stored once by git, so the bundle shrinks to almost nothing.
    """
    pictures = sorted(pics.iterdir())
    if not pictures or any(p.suffix != ".webp" for p in pictures):
        sys.exit(f"{pics}: expected only .webp product pictures")
    for p in pictures:
        p.write_bytes(PLACEHOLDER_WEBP)


def build_catalog_repo() -> Path:
    repo = REPOS / "catalog"
    scaffold_repo(repo, CATALOG_README, platform_versions() | {"eShop.Ordering.Contracts": CONTRACTS_VERSION})
    copy_tree(UPSTREAM / "src" / "Catalog.API", repo / "src" / "Catalog.API")
    (repo / "src" / "Shared").mkdir()
    for f in ["ActivityExtensions.cs", "MigrateDbContextExtensions.cs"]:
        shutil.copy2(UPSTREAM / "src" / "Shared" / f, repo / "src" / "Shared" / f)
    copy_tree(UPSTREAM / "tests" / "Catalog.FunctionalTests", repo / "tests" / "Catalog.FunctionalTests")
    shrink_product_pictures(repo / "src" / "Catalog.API" / "Pics")

    # Catalog.Contracts: the events Catalog publishes.
    contracts = repo / "src" / "Catalog.Contracts"
    contracts.mkdir()
    (contracts / "Catalog.Contracts.csproj").write_text(contracts_csproj("Catalog"))
    (contracts / "GlobalUsings.cs").write_text(CONTRACTS_GLOBAL_USINGS)
    events = repo / "src" / "Catalog.API" / "IntegrationEvents" / "Events"
    for name in ["OrderStockConfirmedIntegrationEvent", "OrderStockRejectedIntegrationEvent",
                 "ProductPriceChangedIntegrationEvent", "ConfirmedOrderStockItem"]:
        move_event(events / f"{name}.cs", contracts / "IntegrationEvents", "eShop.Catalog.Contracts.IntegrationEvents")
    # Catalog's private copies of Ordering's events are replaced by the eShop.Ordering.Contracts package.
    for name in ["OrderStatusChangedToAwaitingValidationIntegrationEvent", "OrderStatusChangedToPaidIntegrationEvent",
                 "OrderStockItem"]:
        (events / f"{name}.cs").unlink()
    events.rmdir()

    api = repo / "src" / "Catalog.API"
    project_refs_to_packages(api / "Catalog.API.csproj", ["EventBusRabbitMQ", "IntegrationEventLogEF", "eShop.ServiceDefaults"])
    add_item_group(api / "Catalog.API.csproj",
                   '    <ProjectReference Include="..\\Catalog.Contracts\\Catalog.Contracts.csproj" />\n'
                   '    <PackageReference Include="eShop.Ordering.Contracts" />\n')
    edit(api / "GlobalUsings.cs", ("global using eShop.Catalog.API.IntegrationEvents.Events;",
                                   "global using eShop.Catalog.Contracts.IntegrationEvents;\n"
                                   "global using eShop.Ordering.Contracts.IntegrationEvents;"))
    check_paths_inside(repo)
    return repo


ORDERING_PUBLISHED = [
    "OrderStartedIntegrationEvent",
    "OrderStatusChangedToAwaitingValidationIntegrationEvent",  # also defines OrderStockItem
    "OrderStatusChangedToCancelledIntegrationEvent",
    "OrderStatusChangedToPaidIntegrationEvent",
    "OrderStatusChangedToShippedIntegrationEvent",
    "OrderStatusChangedToStockConfirmedIntegrationEvent",
    "OrderStatusChangedTosubmittedIntegrationEvent",  # upstream file name; class is ...ToSubmitted...
]


def build_ordering_repo() -> Path:
    repo = REPOS / "ordering"
    scaffold_repo(repo, ORDERING_README, platform_versions() | {"eShop.Catalog.Contracts": CONTRACTS_VERSION})
    for name in ["Ordering.API", "Ordering.Domain", "Ordering.Infrastructure"]:
        copy_tree(UPSTREAM / "src" / name, repo / "src" / name)
    (repo / "src" / "Shared").mkdir()
    for f in ["ActivityExtensions.cs", "MigrateDbContextExtensions.cs"]:
        shutil.copy2(UPSTREAM / "src" / "Shared" / f, repo / "src" / "Shared" / f)
    for name in ["Ordering.UnitTests", "Ordering.FunctionalTests"]:
        copy_tree(UPSTREAM / "tests" / name, repo / "tests" / name)

    # Ordering.Contracts: the events Ordering publishes. OrderStatus travels as a string:
    # the domain enum already serializes with JsonStringEnumConverter, so the wire format is unchanged
    # and the package does not drag in Ordering.Domain.
    contracts = repo / "src" / "Ordering.Contracts"
    contracts.mkdir()
    (contracts / "Ordering.Contracts.csproj").write_text(contracts_csproj("Ordering"))
    (contracts / "GlobalUsings.cs").write_text(CONTRACTS_GLOBAL_USINGS)
    events = repo / "src" / "Ordering.API" / "Application" / "IntegrationEvents" / "Events"
    for name in ORDERING_PUBLISHED:
        moved = move_event(events / f"{name}.cs", contracts / "IntegrationEvents",
                           "eShop.Ordering.Contracts.IntegrationEvents")
        text = moved.read_text()
        text = text.replace("public OrderStatus OrderStatus { get; }", "public string OrderStatus { get; }")
        text = text.replace("OrderStatus orderStatus", "string orderStatus")
        moved.write_text(text)
    # Ordering's private copies of Catalog's events are replaced by the eShop.Catalog.Contracts package.
    for name in ["OrderStockConfirmedIntegrationEvent", "OrderStockRejectedIntegrationEvent"]:
        (events / f"{name}.cs").unlink()

    handlers = repo / "src" / "Ordering.API" / "Application" / "DomainEventHandlers"
    replaced = 0
    for f in handlers.glob("*.cs"):
        text = f.read_text(encoding="utf-8-sig")
        text, n = re.subn(r"\b((?:domainEvent\.Order|order)\.OrderStatus)(?=,)", r"\1.ToString()", text)
        if n:
            f.write_text(text, encoding="utf-8")
            replaced += n
    if replaced != 6:
        sys.exit(f"expected 6 OrderStatus call sites in domain event handlers, changed {replaced}")

    api = repo / "src" / "Ordering.API"
    project_refs_to_packages(api / "Ordering.API.csproj", ["EventBusRabbitMQ", "IntegrationEventLogEF", "eShop.ServiceDefaults"])
    add_item_group(api / "Ordering.API.csproj",
                   '    <ProjectReference Include="..\\Ordering.Contracts\\Ordering.Contracts.csproj" />\n'
                   '    <PackageReference Include="eShop.Catalog.Contracts" />\n')
    project_refs_to_packages(repo / "src" / "Ordering.Infrastructure" / "Ordering.Infrastructure.csproj",
                             ["IntegrationEventLogEF"])
    edit(api / "GlobalUsings.cs", ("global using eShop.Ordering.API.Application.IntegrationEvents.Events;",
                                   "global using eShop.Ordering.API.Application.IntegrationEvents.Events;\n"
                                   "global using eShop.Ordering.Contracts.IntegrationEvents;\n"
                                   "global using eShop.Catalog.Contracts.IntegrationEvents;"))

    # Functional tests started the whole Identity.API (another service) only to obtain its URL;
    # requests are already authenticated by AutoAuthorizeMiddleware, so a placeholder URL is enough.
    ft = repo / "tests" / "Ordering.FunctionalTests"
    edit(ft / "Ordering.FunctionalTests.csproj",
         ('    <PackageReference Include="Aspire.Hosting.Dotnet" />\n', ""),
         ('  <ItemGroup>\n    <Compile Include="..\\Shared\\RepositoryPaths.cs" Link="Shared\\RepositoryPaths.cs" />\n  </ItemGroup>\n\n', ""))
    edit(ft / "OrderingApiFixture.cs",
         ("using Aspire.Hosting.Dotnet;\n", ""),
         ("using eShop.Tests.Shared;\n", ""),
         ("    public IResourceBuilder<PostgresServerResource> IdentityDB { get; private set; }\n", ""),
         ("    public IResourceBuilder<DotnetProjectResource> IdentityApi { get; private set; }\n", ""),
         ('        IdentityDB = appBuilder.AddPostgres("IdentityDB");\n', ""),
         ('        IdentityApi = appBuilder.AddDotnetProject("identity-api", RepositoryPaths.ProjectPath("Identity.API", "Identity.API.csproj")).WithReference(IdentityDB);\n', ""),
         ('IdentityApi.GetEndpoint("http").Url', '"http://identity-api.invalid"'))
    check_paths_inside(repo)
    return repo


def build_contracts_repo() -> Path:
    repo = REPOS / "contracts"
    scaffold_repo(repo, CONTRACTS_README, platform_versions() | {
        "eShop.Catalog.Contracts": CONTRACTS_VERSION, "eShop.Ordering.Contracts": CONTRACTS_VERSION})
    tests = repo / "tests" / "Contracts.Tests"
    shutil.copytree(ROOT / "scripts" / "contracts_tests", tests)
    check_paths_inside(repo)
    return repo


def main() -> None:
    if REPOS.exists() and "--force" not in sys.argv:
        sys.exit("data/repos already exists. Re-running the split deletes the repos and their git history; "
                 "pass --force if that is what you want (to restore from fixtures, use scripts/bootstrap.py).")
    ensure_upstream()
    reset_outputs()
    build_platform_packages()
    catalog = build_catalog_repo()
    ordering = build_ordering_repo()
    # Publish both contracts packages before either service restores the other's.
    run(["dotnet", "pack", "src/Catalog.Contracts/Catalog.Contracts.csproj", "-c", "Release", "-o", str(FEED), "-nologo"], catalog)
    run(["dotnet", "pack", "src/Ordering.Contracts/Ordering.Contracts.csproj", "-c", "Release", "-o", str(FEED), "-nologo"], ordering)
    contracts = build_contracts_repo()
    for repo, name in [(catalog, "catalog"), (ordering, "ordering"), (contracts, "contracts")]:
        make_solution(repo, name)
        run(["dotnet", "build", f"{name}.slnx", "-nologo", "-v", "q"], repo)
    # Record the 1.0.0 contracts as the approved baseline that future contract changes are compared to.
    run(["dotnet", "test", "--project", "tests/Contracts.Tests", "--no-build"], contracts,
        env=os.environ | {"CONTRACTS_APPROVE": "1"})
    git_commit(catalog, f"Import Catalog from dotnet/eShop@{UPSTREAM_SHA}; publish eShop.Catalog.Contracts")
    git_commit(ordering, f"Import Ordering from dotnet/eShop@{UPSTREAM_SHA}; publish eShop.Ordering.Contracts")
    git_commit(contracts, "Contract tests for eShop.Catalog.Contracts and eShop.Ordering.Contracts")
    print("\nfeed:", ", ".join(sorted(p.name for p in FEED.glob("*.nupkg"))))
    print("done: data/repos/{catalog,ordering,contracts}")


# ---------------------------------------------------------------- READMEs

CATALOG_README = f"""# catalog

Catalog service, split from [dotnet/eShop](https://github.com/dotnet/eShop) @ `{UPSTREAM_SHA}` (MIT, see LICENSE).

- `src/Catalog.API`: the service.
- `src/Catalog.Contracts`: integration events Catalog publishes, packed as **eShop.Catalog.Contracts**.
- Consumes **eShop.Ordering.Contracts** (events from Ordering) from the NuGet feed.

Changing a contract: edit `src/Catalog.Contracts`, bump `<Version>` in its csproj, `dotnet pack` to the feed,
then update `eShop.Catalog.Contracts` in the ordering and contracts repos' `Directory.Packages.props`.
"""

ORDERING_README = f"""# ordering

Ordering service, split from [dotnet/eShop](https://github.com/dotnet/eShop) @ `{UPSTREAM_SHA}` (MIT, see LICENSE).

- `src/Ordering.API`, `src/Ordering.Domain`, `src/Ordering.Infrastructure`: the service.
- `src/Ordering.Contracts`: integration events Ordering publishes, packed as **eShop.Ordering.Contracts**.
- Consumes **eShop.Catalog.Contracts** (events from Catalog) from the NuGet feed.

Changing a contract: edit `src/Ordering.Contracts`, bump `<Version>` in its csproj, `dotnet pack` to the feed,
then update `eShop.Ordering.Contracts` in the catalog and contracts repos' `Directory.Packages.props`.
"""

CONTRACTS_README = """# contracts

Pulls in **eShop.Catalog.Contracts** and **eShop.Ordering.Contracts** from the NuGet feed and tests them together:

- API surface snapshots (`tests/Contracts.Tests/approved/*.txt`): any rename, removal or type change fails.
- JSON round-trip for every event, using the event bus's default serializer settings.
- Every event a service subscribes to still exists under the same name (RabbitMQ routes by type name).
"""


if __name__ == "__main__":
    main()
