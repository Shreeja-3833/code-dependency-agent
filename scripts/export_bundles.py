"""Save data/repos/* and data/feed into fixtures/ so they can be committed to this repo.

    fixtures/repos/<name>.bundle   each split repo, with its full git history, as one file
    fixtures/feed/*.nupkg          every package version ever published to the local feed

Run this after committing changes inside any of the split repos, then commit fixtures/.

Usage:  .venv/bin/python scripts/export_bundles.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys

from split_eshop import FEED, REPOS, ROOT, run

FIXTURES = ROOT / "fixtures"
REPO_NAMES = ["catalog", "ordering", "contracts"]


def main() -> None:
    bundles = FIXTURES / "repos"
    bundles.mkdir(parents=True, exist_ok=True)
    for name in REPO_NAMES:
        repo = REPOS / name
        if not (repo / ".git").exists():
            sys.exit(f"{repo} is missing; run scripts/split_eshop.py or scripts/bootstrap.py first")
        status = subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout
        if status.strip():
            sys.exit(f"{name} has uncommitted changes; commit them in data/repos/{name} first:\n{status}")
        bundle = bundles / f"{name}.bundle"
        run(["git", "bundle", "create", "-q", str(bundle), "--all"], repo)
        run(["git", "bundle", "verify", "-q", str(bundle)], repo)

    feed = FIXTURES / "feed"
    shutil.rmtree(feed, ignore_errors=True)
    feed.mkdir()
    for pkg in sorted(FEED.glob("*.nupkg")):
        shutil.copy2(pkg, feed / pkg.name)

    for f in sorted(FIXTURES.rglob("*.*")):
        print(f"{f.relative_to(ROOT)}  {f.stat().st_size / 1024:,.0f} KB")


if __name__ == "__main__":
    main()
