"""The structured answer both approaches return, so the RAG baseline (A) and the agent (B) are scored identically.

Scoring (later, in evals) compares:
- files_to_change           against the files actually changed       -> precision/recall of repos and files
- breakpoints               against actual compile and test failures -> precision/recall of breakpoints
- workflow                  against the reference plan               -> LLM-as-a-judge (order, completeness, clarity)
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Repo = Literal["catalog", "ordering", "contracts"]


class FileChange(BaseModel):
    repo: Repo
    file: str = Field(description="Path relative to the repo root, e.g. src/Catalog.Contracts/IntegrationEvents/OrderStockConfirmedIntegrationEvent.cs")
    change: str = Field(description="What to change in this file, in one sentence")
    new_file: bool = Field(False, description="True only for a file this change creates; it does not exist yet")


class PackageBump(BaseModel):
    package: str = Field(description="NuGet package id, e.g. eShop.Catalog.Contracts")
    from_version: str
    to_version: str


class WorkflowStep(BaseModel):
    order: int = Field(description="1 for the first step; steps run in this order")
    repo: Repo
    action: str = Field(description="What to do in this repo, e.g. edit the contract, bump the package version and publish it")
    files: list[str] = Field(default_factory=list, description="Repo-relative files touched in this step")
    package_bumps: list[PackageBump] = Field(default_factory=list,
                                             description="Packages published or re-referenced in this step")


class Breakpoint(BaseModel):
    repo: Repo
    file: str = Field(description="Repo-relative file that breaks (fails to compile, or holds the failing test)")
    symbol: str = Field(description="The class, method or test that breaks, e.g. OrderStockConfirmedIntegrationEventHandler.Handle")
    kind: Literal["compile", "test", "runtime"] = Field(
        description="compile = build error; test = a test fails; runtime = builds and passes tests but misbehaves")
    reason: str = Field(description="Why it breaks, in one sentence")
    covering_tests: list[str] = Field(default_factory=list,
                                      description="Tests that would catch this, as Class.Method, e.g. OrderingApiTests.CancelWithEmptyGuidFails")


class ImpactPlan(BaseModel):
    summary: str = Field(description="Two or three sentences: what changes and what it affects")
    files_to_change: list[FileChange]
    workflow: list[WorkflowStep] = Field(description="Ordered steps across repos")
    breakpoints: list[Breakpoint] = Field(description="Consumers that will break if the change is made, and why")
    assumptions: list[str] = Field(default_factory=list,
                                   description="Anything assumed or uncertain because the context did not show it")
