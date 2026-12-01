"""Recreate the three eShop repos and the local NuGet feed from fixtures/, then build them.

    fixtures/repos/<name>.bundle  ->  data/repos/<name>   (git clone of the bundle)
    fixtures/feed/*.nupkg         ->  data/feed/

Needs: .NET SDK (see global.json), internet access to nuget.org, and Docker running for --test
(the functional tests start Postgres containers).

Usage:  .venv/bin/python scripts/bootstrap.py [--test] [--force]
    --test   also run every test project and print a summary
    --force  replace existing data/repos and data/feed (discards local work in them)
"""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

from split_eshop import FEED, OUR_PACKAGE_IDS, REPOS, ROOT, run

FIXTURES = ROOT / "fixtures"
REPO_NAMES = ["catalog", "ordering", "contracts"]


def restore(force: bool) -> None:
    existing = [n for n in REPO_NAMES if (REPOS / n).exists()]
    if existing and not force:
        sys.exit(f"data/repos/{{{','.join(existing)}}} already exist; pass --force to replace them.")
    for name in REPO_NAMES:
        shutil.rmtree(REPOS / name, ignore_errors=True)
    shutil.rmtree(FEED, ignore_errors=True)

    shutil.copytree(FIXTURES / "feed", FEED)
    # NuGet caches packages by id+version; drop ours so the restored feed is what gets used.
    cache = Path.home() / ".nuget" / "packages"
    for pkg in OUR_PACKAGE_IDS:
        shutil.rmtree(cache / pkg.lower(), ignore_errors=True)

    REPOS.mkdir(parents=True, exist_ok=True)
    for name in REPO_NAMES:
        run(["git", "clone", "-q", str(FIXTURES / "repos" / f"{name}.bundle"), str(REPOS / name)], ROOT)
        run(["git", "remote", "remove", "origin"], REPOS / name)


def build() -> None:
    for name in REPO_NAMES:
        run(["dotnet", "build", f"{name}.slnx", "-nologo", "-v", "q"], REPOS / name)


def test() -> bool:
    ok = True
    print(f"\n{'repo':<10} {'test project':<28} {'passed':>8}")
    for name in REPO_NAMES:
        repo = REPOS / name
        for csproj in sorted(repo.glob("tests/*/*.csproj")):
            project = csproj.parent.relative_to(repo).as_posix()
            out = subprocess.run(["dotnet", "test", "--project", project, "--no-build"],
                                 cwd=repo, capture_output=True, text=True).stdout
            total = re.search(r"total:\s*(\d+)", out)
            passed = re.search(r"succeeded:\s*(\d+)", out)
            summary = f"{passed.group(1)}/{total.group(1)}" if total and passed else "error"
            ok &= bool(total and passed and total.group(1) == passed.group(1))
            print(f"{name:<10} {csproj.parent.name:<28} {summary:>8}")
    return ok


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--test", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    restore(args.force)
    build()
    if args.test and not test():
        sys.exit("some tests failed")
    print("\nready: data/repos/{catalog,ordering,contracts}, feed in data/feed")


if __name__ == "__main__":
    main()
