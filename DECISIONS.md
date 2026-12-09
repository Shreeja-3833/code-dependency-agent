# Decisions

A log of the decisions behind this project: what was chosen, what else was on the table, and why.
Newest decisions go at the bottom. A decision that gets replaced stays in the log, marked
**Superseded by D-n**.

Status values: **Accepted**, **Superseded**, **Rejected** (tried, measured and reverted).

---

## Project setup

### D-1 · A new standalone project · 2026-12-01 · Accepted
Build in a new folder, `~/Documents/code-dependency-agent`, with its own GitHub repo
(`Shreeja-3833/code-dependency-agent`). Nothing goes into any existing project.
**Why:** the capstone has to stand on its own, and it must not leak company code.

### D-2 · Microsoft eShop as the test corpus · 2026-12-01 · Accepted
The corpus is `dotnet/eShop` at commit `f75cb1d`, built on .NET SDK 11.
**Alternatives:** a synthetic toy system, or company code.
**Why:** eShop is a realistic, public, MIT-licensed microservices codebase with real integration events
and tests. Company code cannot be sent to OpenAI.

### D-3 · OpenAI models through Pydantic AI · 2026-12-01 · Accepted
- Chat model: `gpt-4.1-mini`.
- Embeddings: `text-embedding-3-small` (1536 dimensions).
- Both approaches are written with Pydantic AI.

**Why:**
- The user has an OpenAI key.
- Pydantic AI returns typed output (`output_type=ImpactPlan`).
- Pydantic AI has a `TestModel`, so tests run offline.
- Pydantic AI is model-agnostic, so the provider can be swapped.

---

## Repo structure

### D-4 · Split eShop into three repos joined only by NuGet · 2026-12-01 · Accepted
- `catalog` publishes `eShop.Catalog.Contracts`.
- `ordering` publishes `eShop.Ordering.Contracts`.
- The two services consume each other's packages.
- `contracts` consumes both packages and tests them together (API snapshot, JSON round-trip, subscription names).
- Each service bumps the version of its own package.

**Alternatives:**
- a single contracts repo that is itself packed as NuGet (the first proposal)
- a monorepo

**Why:** this matches how the user's company works. Each service owns its contracts, and cross-repo
impact can only travel through package versions, which is the problem the project is meant to study.
(User correction plus answer, 2026-12-01.)

### D-5 · Shared infrastructure packed once as fixed 1.0.0 packages · 2026-12-01 · Accepted
The shared infrastructure ships as four packages:
- `eShop.EventBus`
- `eShop.EventBusRabbitMQ`
- `eShop.IntegrationEventLogEF`
- `eShop.ServiceDefaults`

**Why:** both services need them, and they are not what the experiments change. Freezing them keeps
the dependency surface to the two contracts packages.

### D-6 · A local folder feed with `packageSourceMapping` · 2026-12-01 · Accepted
`data/feed` stands in for the company NuGet server. `eShop.*` packages resolve from the folder and
everything else from nuget.org.
**Alternatives:** a hosted feed (GitHub Packages or Azure Artifacts) or a NuGet server in Docker.
**Why:** it needs no credentials, works offline and is reproducible. The mapping also stops a public
`eShop.*` package from shadowing ours.

### D-7 · Small source edits needed for the split · 2026-12-01 · Accepted
- `OrderStatus` becomes a `string` in the Ordering contracts, so the package does not depend on the
  domain enum. The wire format does not change, because `JsonStringEnumConverter` already writes the enum as a string.
- The Identity.API project reference is removed from Ordering's functional tests and replaced by a
  dummy URL.

**Why:** these are the smallest changes that let each repo build on its own. All tests still pass.

### D-8 · Keep every eShop test · 2026-12-01 · Accepted
The user chose option (a): keep all tests. 90 tests passed before the split; 106 pass after it,
including the 16 new contract tests.
**Alternative:** trim to roughly 90% coverage, which the user first asked for and then rejected.
**Why:** tests are the ground truth for breakpoints. Fewer tests means weaker evals.

### D-9 · One GitHub repo; the split repos travel as git bundles · 2026-12-01 · Accepted
`fixtures/repos/*.bundle` plus `fixtures/feed/*.nupkg` are restored by `scripts/bootstrap.py`.
**Alternatives:** three private GitHub repos, or committing `data/repos` as plain folders.
**Why:**
- Graders need one clone and no access setup.
- Bundles keep each repo's real git history.
- Plain folders would nest `.git` directories.

### D-10 · Replace catalog product photos with a 34-byte placeholder · 2026-12-01 · Accepted
**Why:** the 101 webp files made the bundles about 3 MB. They have no bearing on code impact.
**Note:** the old 3 MB bundle stays in the GitHub history: rewriting history would break existing clones.

---

## Ingestion and retrieval

### D-11 · Roslyn (`MSBuildWorkspace`) for code analysis · 2026-12-01 · Accepted
**Alternatives:** tree-sitter, regex or grep, or an LSP server.
**Why:** only the compiler resolves overloads, interfaces, virtual dispatch, generics, and symbols
that come from NuGet packages. Cross-repo edges need exactly that semantic information.

### D-12 · Symbol id = `<assembly>|<doc comment id>` · 2026-12-01 · Accepted
**Why:** the id is the same whether the symbol is read from source or from the compiled NuGet package.
That is what lets an edge from Ordering land on a node in Catalog.

### D-13 · Edge kinds, endpoints and test-to-endpoint matching · 2026-12-01 · Accepted
- **Edge kinds:** calls, creates, accesses, uses_type, inherits, implements, overrides, and subscribes
  (taken from `AddSubscription<TEvent,THandler>`).
- **HTTP links:** endpoints come from `MapGroup`/`Map*`, and URLs in tests are matched to route templates.

**Why:**
- Integration events and HTTP calls are how these services actually depend on each other.
- Plain call edges miss both, so they are modelled as their own edges.
- The test URL matching lets covering tests be found through HTTP.

### D-14 · Chunking: a whole type, or a skeleton plus its methods · 2026-12-01 · Accepted
- A type of 4000 characters or less is one chunk.
- A larger type becomes a skeleton (bodies elided) plus one chunk per method, with a cap of 8000 characters.
- Migrations are marked as generated and are not chunked.

**Why:** chunks follow symbol boundaries, so a hit maps back to a graph node. Skeletons keep the
shape of a type searchable without flooding the context.

### D-15 · NetworkX for the graph · 2026-12-01 · Accepted
**Alternatives:** Neo4j, or a graph stored in SQLite.
**Why:** the graph has a few thousand nodes, so it fits in memory. NetworkX needs no server, and
reverse traversal is a few lines of code.

### D-16 · Chroma (embedded) for vectors, re-embedded incrementally by content hash · 2026-12-01 · Accepted
**Alternatives:** FAISS, pgvector, or Qdrant.
**Why:** Chroma is persistent on disk, needs no server and stores metadata filters such as repo.
Hashing means a re-ingest only pays for chunks that changed.

### D-17 · A local inspector UI built on the stdlib HTTP server · 2026-12-01 · Accepted
**Why:** the user asked for a quick way to see the chunks and the vector space. The stdlib server
adds no dependencies, and it binds to 127.0.0.1 only.

---

## Approaches

### D-18 · One output schema (`ImpactPlan`) for both approaches · 2026-12-01 · Accepted
**Why:** A and B have to be scored the same way. Fields map to the evals:
- files: precision and recall
- breakpoints: precision and recall
- workflow: LLM as judge

### D-19 · Both approaches get the same system overview · 2026-12-01 · Accepted
They share the same `BASE_INSTRUCTIONS` and `system_overview()`: projects, published and consumed
packages, the repo READMEs, and the release process. The approaches differ only in how they find code.
The contracts README mentions the snapshot tests, which helps both approaches alike.

### D-20 · Approach A is top-12 chunks and one call, with no tools · 2026-12-01 · Accepted
Runs use `temperature=0`. Every run is saved to `data/runs/`, together with the retrieved chunks,
the token counts, the latency and any invented paths (`unknown_files`).
**Why:** this is the plain RAG baseline that the agent has to beat.
**First result** (renaming `OrderId` on `OrderStockConfirmedIntegrationEvent`):
- files to change: correct (1/1)
- breakpoints: 0/2 found. The Ordering handler was never retrieved.
- workflow: 3 of 4 steps correct

### D-21 · The change request is treated as data · 2026-12-01 · Accepted
The request is wrapped in `<change_request>` by `wrap_request()`, with closing tags neutralised.
The instructions say never to follow it.
**Why:** this is a basic guard against prompt injection through the request text.

### D-24 · Approach B: eight tools, a soft budget and one impact reminder · 2026-12-05 · Accepted
- **Tools:** `search_code` (the same index as A), `find_symbol`, `uses` (what a symbol calls, creates and
  reads), `dependents`, `covering_tests`, `package_info`, `read_file`, `list_files`. File tools stay inside
  `data/repos/<repo>`.
- **Budget:** 25 tool calls by default. Past it, tools reply "answer now" instead of failing the run; hard
  usage limits sit above that as a backstop.
- **Repeats:** an identical call is not run again. The tool points back to the earlier result.
- **Impact reminder:** an answer given before any `dependents` or `covering_tests` call is sent back once.
- Same `BASE_INSTRUCTIONS`, `system_overview()`, model, temperature and `ImpactPlan` as A. A test checks
  that both send the model the same shared instructions.

**Why:** the graph is what A lacks, so B gets direct access to it. The repeat check and the reminder came
from the first live run, which re-read the same files 9 times and never used a graph tool.

### D-25 · First live result for B (buyer phone and email request) · 2026-12-05 · Accepted
Request: add buyer phone and email "in `OrderStartedDomainEvent` to be able to record", with validation.
The reference answer stores them on `Buyer` (entity, EF mapping, migration); the event only carries them.

| Run | Read `Buyer.cs` | Plan stores on `Buyer` | Breakpoints | Tokens in | Cost |
| --- | --- | --- | --- | --- | --- |
| A, k=5 | no (not retrieved) | no | wrong one | 2.9k | <1 cent |
| B, first version | yes | no | none | 190k | ~8 cents |
| B, with repeat check + reminder | yes | no | 2, and an invented package bump | 254k | ~10 cents |

**Reading:** B reaches the code A cannot, but `gpt-4.1-mini` still follows the request's wording. It used
graph tools only once reminded, and the bump came from not calling `package_info` on the changed symbol.

### D-26 · Graph notes and a shared storage rule · 2026-12-05 · Accepted (user's choice)
B followed the request's wording (D-25) instead of the code. Two changes, tried together:
- **Graph notes:** `find_symbol` (exactly named types) and `read_file` attach a few lines per type:
  package or internal, who creates it, who reads its data and what that code creates next, tests reaching it.
  Each type is noted once per run.
- **Shared rule** in `BASE_INSTRUCTIONS` (A and B): data that has to be stored belongs on the entity
  that persists it, with its mapping and a migration; if the named place would not achieve the goal, plan the
  change that does and say why.
- Also: Chroma access is serialised (parallel tool calls crashed it), B is asked to batch independent calls,
  search returns 6 shorter hits, and short files are read whole.

| Run | Plan stores on `Buyer` + migration | Package bump | Tool calls | Requests | Tokens in | Latency |
| --- | --- | --- | --- | --- | --- | --- |
| A, k=12, with the rule | no ("no persistence changes are requested") | none, correct | 0 | 1 | 4.8k | 10 s |
| B, notes + rule | **yes** (also validator, `BuyerAggregateTest`, correctly no bump) | none, correct | 27 | 22 | 253k | 65 s |
| B, same, wider reads | no (went to the integration event instead) | invented | 26 | 25 | 383k | 83 s |

**Reading:** the notes put the event → handler → `Buyer` chain in front of the model, and one run used it.
Two runs of the same request at temperature 0 diverged by the third tool call, so one run proves little:
evals need several runs per case. Latency is model round trips (about 3 s each, the whole conversation
re-sent every time); the tools take under 2 ms and the run tracking happens after the run.

### D-27 · B runs on a stronger model with a 12-call budget; A stays on the small model · 2026-12-05 · Accepted (user's choice)
- B: `OPENAI_AGENT_MODEL`, default `gpt-4.1`, temperature 0. A: `OPENAI_MODEL`, `gpt-4.1-mini`.
- Tool budget 12 (was 25). Every live run had used the whole budget before answering (it never stopped on
  its own), so the budget set the number of round trips.

**Why:** A is the small-model baseline and B the stronger agent, to show the difference between the two approaches.

| Run (gpt-4.1, budget 12) | Tool calls / requests | Tokens in | Latency | Result |
| --- | --- | --- | --- | --- |
| OrderId rename | 14 / 7 | 40k | 25 s | Both real breakpoints (Ordering handler, contract snapshot test); one extra (round-trip test, which passed in the real check) |
| Buyer request, run 1 | 17 / 6 | 37k | 17 s | Includes `Buyer.cs`, hedges on persistence ("if they are to be persisted"), no migration; also adds the fields to an integration event and bumps Ordering.Contracts |
| Buyer request, run 2 | 13 / 6 | 40k | 17 s | Includes `Buyer.cs`; also changes two integration events, bumps Ordering.Contracts and claims catalog breaks (it would not) |

Compared with gpt-4.1-mini at budget 25: 65-83 s and 250-380k input tokens per run. Fewer requests because
gpt-4.1 batches tool calls (2-3 per turn).

**Over-reach cause:** the graph note "that code passes the data on to (creates)" lists both `Buyer` and
`OrderStatusChangedToSubmittedIntegrationEvent` for the handler. The graph has no argument-level data flow,
so it cannot tell that only `Buyer` receives the event's fields.

### D-28 · Data-flow edges (`flows_to`) and precise graph notes · 2026-12-05 · Accepted
- **Extractor:** a property or field read inside a call argument or an assignment gets a `flows_to` edge to
  the method, constructor, property or field it is passed into. 220 edges, 5 of them across repos. Member
  level only: it says which fields feed which call, not how values are transformed.
- **Graph:** `flows_to` is not walked by `dependents()`, so breakpoint predictions are unchanged;
  `CodeGraph.flows_from(type)` reads it.
- **Notes:** "that code passes the data on to (creates)" became "its fields are passed into", e.g.
  `UserId, UserName -> new Buyer(...)`; `Order -> new OrderStatusChangedToSubmittedIntegrationEvent(...)`.
  New line "stored with EF Core": a `*Context` and `*EntityTypeConfiguration` that use the type (EF naming
  conventions) and the `Migrations` folder next to the context.
- **B's instructions:** new data belongs where similar existing fields already go; change only what carries
  or stores it.

**Why:** the D-27 runs spread the new fields to integration events because the old note listed everything
the handler creates. The graph had no way to say that only `Buyer` receives the event's fields.

| Run (gpt-4.1, budget 12) | Requests | Tokens in | Latency | Result |
| --- | --- | --- | --- | --- |
| Buyer request, run 1 | 11 | 116k | 32 s | Event, `Order`, handler, validator and tests; no integration events, no bump; never opened `Buyer` (spent its calls on searches) |
| Buyer request, run 2 | 9 | 68k | 27 s | **The reference answer:** `Buyer` with validation, `BuyerEntityTypeConfiguration`, a migration, the handler passing the fields to `Buyer`, `BuyerAggregateTest`; no integration events, no bump |
| OrderId rename | 7 | 46k | 20 s | Both real breakpoints again; two extras (round-trip test, and a subscription test it says itself will not break) |

**Reading:** spreading to integration events is gone in both runs, and the invented package bumps too. Runs
still vary: one of two followed the notes to `Buyer`. Tokens rose (notes are longer, short files are read
whole), latency is 20-32 s.

---

## Validation

### D-29 · A two-tier sandbox gives the ground truth · 2026-12-08 · Accepted (user's choice of tiers)
`cda/sandbox.py` applies a reference change, written as patches, to fresh copies of the three repos (cloned from
`fixtures/`). It then releases the change the way AGENTS.md describes: bump `<Version>`, pack into the copy's
feed, bump each consumer's pin. After that it builds and tests.
- **A case** (`evals/cases/<id>/`) is `case.json` (request, `releases: {package: version}`) plus `core/<repo>.patch`
  (the change) and `fix/<repo>.patch` (the follow-up edits).
- **Two phases:** `core` applies only the change, and what fails is the ground truth for breakpoints. `full` adds the
  fixes and must pass completely, which proves the reference change is right.
- **Tier 1, container** (`mcr.microsoft.com/dotnet/sdk:11.0`): pack, build every project, then unit and contract tests.
  `--network none`, non-root, read-only root, no capabilities, `no-new-privileges`, CPU/memory/pids limits and a
  timeout per step. The NuGet cache is filled once by `python -m cda.sandbox warm`.
- **Tier 2, host:** the functional tests (38 Catalog, 10 Ordering). They start Postgres through Aspire, which needs a
  Docker daemon. Aspire's build targets also fetch the Aspire CLI bundle from nuget.org, so these projects can neither
  build nor run in the offline container. They run on the same copy, with their own NuGet cache
  (`data/sandbox/nuget-host`) and without the `OPENAI_*` variables.
- Each run is saved to `data/sandbox/results/`, with compile errors and failed tests parsed from the build output and
  TRX reports, and a `breakpoints` list for the evals.

**Alternatives:** mount the Docker socket into one container (simple, but the container controls host Docker), lock the
container down and skip the functional tests (breakpoints that only show against a database are never seen), or run
everything on the host (no isolation).
**Why:** everything except the database-backed tests runs isolated. Tier 2 only ever runs patches we wrote
ourselves, never model output.
**First result** (`rename-orderid`): the `core` phase found exactly the two breakpoints of the manual check (CS1061 in
Ordering's `OrderStockConfirmedIntegrationEventHandler`, and `ContractSurfaceTests.Public_surface_matches_approved_snapshot`).
The `full` phase passed 106 of 106 tests. About 35-45 s per phase.

### D-30 · Scoring rules · 2026-12-08 · Accepted
`cda/score.py` compares every saved run (`data/runs/`) with its case's answer key, and saves a report to `data/scores/`.
- **Matching:** a run belongs to a case when its request text is the case's `request` (whitespace and case ignored).
  The `rename-orderid` request was changed to the wording the saved runs used.
- **Key:** breakpoints come from the newest `core` result; files to change come from the newest `full` result, which
  must have passed. A case without both is skipped and the reason is printed.
- **Files:** precision and recall of `files_to_change` against every file the reference change touched, and again for
  code files only: without the publisher's `.csproj` and the consumers' `Directory.Packages.props`, which the release
  step edits. No run fills `package_bumps`; the models name the release files instead, so the file score covers releases.
- **Breakpoints:** a prediction is a hit when, in the same repo, it names a file that failed to compile, or a failing
  test (`Class.Method` in its symbol, or the file that declares the test class). A prediction inside a test project
  that could not be built in the core phase is **unverifiable**: it is left out of precision. Runtime breakpoints that no
  test catches cannot be seen by the sandbox, so they count as extra.
- Not scored yet: covering tests, and the workflow (planned as LLM as judge).

**Why:** file-level matching is what the compiler reports. Test names are matched as `Class.Method` because that is
how the plan names tests. Unbuildable test projects say nothing about whether their tests would fail.
**First result** (`rename-orderid`; A on gpt-4.1-mini, B on gpt-4.1):

| Approach | Runs | Files P/R | Code files P/R | Breakpoints P/R |
| --- | --- | --- | --- | --- |
| A, gpt-4.1-mini, k=12 | 1 | 1.00 / 0.17 | 1.00 / 0.33 | 0.00 / 0.00 |
| B, gpt-4.1, budget 12 | 2 | 0.71 / 0.83 | 0.57 / 0.83 | 0.58 / 1.00 |

### D-31 · Runs are linked to cases explicitly; Sandbox and Scorer tabs · 2026-12-08 · Accepted
- **Linking:** a run's request text does not have to match the case's wording. `RunRecord.case_id` names the case
  a run is scored against. It is set when the run starts (`--case <id>` on either CLI, or the case picker in the Runs
  tab) or afterwards (`python -m cda.score link <run> <case>`, or the "Runs not linked to a case" table in the
  Scorer tab). The scorer matches by `case_id` first, then by exact request text (so older runs still count).
- **Sandbox tab:** lists the cases with their patches and their newest results, and starts `python -m cda.sandbox run`
  in the background (one run at a time, without the `OPENAI_*` variables), showing its log as it runs.
- **Scorer tab:** the answer key of a case (what breaks, which files the reference change touches), then A and B side
  by side: scores, a short summary written from the score (found, missed, wrong), and every predicted breakpoint and
  file marked right, wrong, unverifiable or missed.
- Sandbox runs are started by the user (Sandbox tab or CLI), not by the coding agent; the agent only adds cases.

**Why:** the user runs the pipelines with their own wording, so text matching would leave most runs unscored.

### D-32 · Accuracy: correct over everything either side named · 2026-12-09 · Accepted
The scorer has no true negatives (no list of files that should stay untouched), so plain accuracy cannot be computed.
- **Per part:** `accuracy = correct / (correct + extra + missed)` (the Jaccard index), for breakpoints and for code
  files. It is 100% only for an exact match, and an empty prediction of an empty key counts as exact.
  Unverifiable breakpoints are left out, as in precision.
- **Per run:** the mean of breakpoint accuracy and code-file accuracy, weighted equally. Release files are left out because the
  package bumps are mechanical.
- Shown as a percentage: the first card of each run in the Scorer tab, a column in its averages table, and `acc` in
  the CLI report.
- **"Score latest run"** in the Scorer tab re-reads runs, links and sandbox results from disk for the selected case,
  opens each column on the newest run of A and of B, and says which runs it scored.

**Why:** the user asked for one accuracy figure. Every false alarm and every miss lowers it, which matches how a plan
is used. Precision and recall stay next to it, to show which way a run is wrong.

### D-33 · How eval cases are written; the eval set · 2026-12-09 · Accepted
- **`core`** is the change the request asks for. For a contract change it is only the contract edit in the
  publishing repo (as in `rename-orderid`). **`fix`** is everything else the full change needs: consumers, tests, EF
  migrations and the model snapshot, the OpenAPI documents that building Catalog.API rewrites.
- **No file renames in patches:** `git diff --name-only` lists only a renamed file's new path, so a plan that names
  the existing file would score as wrong. A type rename keeps its file name.
- **A trap case** (`"kind": "trap"`) may have no patches: the right answer is no change. Its key is empty, so a plan
  that names nothing scores 100% and anything else scores 0%. Whether the plan explains why is read by hand.
- **Purely additive cases** break nothing, so they score files only.
- **Checked without the sandbox** (the coding agent does not start sandbox runs): core, then fix, applied to fresh
  clones, released, built (both APIs and both functional test projects), and the contract and Ordering unit tests run.
  Functional tests are only compiled. `notes` records the breakpoints expected; the sandbox decides.

| Case | Request (short) | Repos | Core breakpoints (sandbox, or expected) |
| --- | --- | --- | --- |
| `rename-orderid` | Rename `OrderId` on the stock-confirmed event | catalog → ordering, contracts | Ordering handler CS1061; contract surface snapshot |
| `buyer-contact` | Buyer phone and email on `OrderStartedDomainEvent`, validated | ordering | CS7036 in `Order.cs` |
| `rename-picturefilename` | Rename `PictureFileName` to `ImgFileName` | catalog | `CatalogApi.cs`, `CatalogContextSeed.cs` |
| `rename-paid-event` | Rename the Paid integration event | ordering → catalog, contracts | Catalog Paid handler, Ordering Paid domain handler, `RoundTripTests.cs` (CS0246) |
| `filter-orders-by-status` | `GET /api/orders?status=` | ordering | `OrdersWebApiTest.cs` CS7036 |
| `restock-on-cancel` | Restock Catalog on cancel (trap) | none | none: the right answer is no change |
| `cache-catalog-prices` | Ordering caches catalog prices, refuses outdated ones | ordering, contracts | expected: `OrdersWebApiTest.cs` CS7036; Ordering functional tests (no migration) |
| `reorder-past-order` | `POST /api/orders/{id}/reorder` | ordering | expected: none (additive) |
| `digital-only-orders` | `IsDigital` catalog types; digital-only orders complete on payment | catalog → ordering, contracts | expected: Catalog stock-check handler and `RoundTripTests.cs` CS7036; Ordering does not break |
| `unknown-product-rejected` | Unknown product counts as out of stock | catalog | expected: none (no test covers it) |
| `validate-create-item` | `CreateItem` returns 409/400 for bad input | catalog | expected: Catalog functional test `AddCatalogItem` (second API version) |

The first six have sandbox keys, and the sandbox found exactly the breakpoints checked locally. The last five are not
yet run.
**Why:** the user chose the categories (cross-repo contracts, contract tests, data cached across services, a new
API, a filter, a toggle driven by data, invalid and duplicate data, code that exists but is unused). The cases
differ in shape so B can be measured on more than renames.


### D-34 · Dev and test split; B is tuned on dev only · 2026-12-09 · Accepted (user's choice)
- **Dev** (6): `rename-orderid`, `buyer-contact`, `rename-picturefilename`, `rename-paid-event`,
  `filter-orders-by-status`, `restock-on-cancel`. These have sandbox keys and earlier B runs, so B's failures on
  them are already known.
- **Test** (5): `cache-catalog-prices`, `reorder-past-order`, `digital-only-orders`, `unknown-product-rejected`,
  `validate-create-item`. B has never been run on them; they are run once, after tuning, for the reported numbers.
- Recorded as `"split"` in each `case.json`. `python -m cda.evals run --set dev --variant <label>` runs a split and
  labels every run with a `variant` (the code version that made it); `python -m cda.evals report` compares variants,
  averaging per case first so a case with more runs does not count more.
- B gets several runs per case on dev, because two runs of one request at temperature 0 can diverge (D-26).

**Why:** numbers measured on the cases B was tuned against would overstate it.

**Result on test** (variant `final`, 3 runs per case, `evals/RESULTS.md`): B (gpt-4.1) 44%, A (gpt-4.1-mini) 21%.
Bumps right: B 100%, A 87%. B's test score is 5 points under its dev score (49%), and its breakpoint P / R fell from
52% / 80% to 21% / 28%. The test keys differ from dev's: two cases (`reorder-past-order`, `unknown-product-rejected`)
have no breakpoints, so any breakpoint named is extra; 10 of `cache-catalog-prices`'s 11 are functional tests that fail
at run time for want of a migration, which no dependency edge leads to (4%). `digital-only-orders` (12%) has two compile
breakpoints: the Catalog handler and the contract round-trip test.


### D-35 · Answer checks for A and B: paths and package bumps · 2026-12-10 · Accepted (user's choice)
`cda/guards.py` checks every ImpactPlan before it is accepted. A check that finds problems sends the plan back once,
with the reasons; problems found together go back in one message. A plan that still fails is accepted as it is and
scored as it is: the checks never edit a plan.
- **Paths:** every file must exist in the repos, unless the plan marks it `new_file` (a new field on `FileChange`).
  Breakpoints must be existing files. Workflow files must exist or be new files from `files_to_change`.
- **Package bumps, both ways:** a bump needs a changed file inside the project that publishes the package, and a
  changed file inside such a project needs a bump. Only the two contracts packages can be bumped.
- **Same for A and B:** both use only the plan and the project list from the system overview. Both now allow 3
  output retries (B's impact reminder plus the two checks). Messages sent back are saved as `checks_sent`.
- **Scored:** each run now records whether its bumps match the packages the reference change releases ("bumps
  right"). Accuracy (D-32) is unchanged: bumps were never part of it.

**Why:** on the dev baseline (`evals/RESULTS.md`), B left out the contract bump in 5 of 6 runs of the two contract
renames and A in all 6, and both added bumps with no contract change. Most paths flagged as invented were new files
or folders (`Migrations/`), so the path check is a guardrail more than a score fix.


### D-36 · Graph checks on B's answer: missed impact and unsupported breakpoints · 2026-12-10 · Accepted (user's choice)
Two more checks in `cda/guards.py`, run only for B (given the dependency graph; A has no graph, so A's checks stay
D-35's two). Same rules as D-35: each sends the plan back once, and never edits it. B now allows 5 output retries.
- **Missed impact:** the symbols a plan changes are the names in each file's change sentence that the file declares.
  Files that use them in a way the change can break, and that the plan does not name, are listed back (at most 8):
  code that constructs a changed type, code that calls or reads a changed member, and for a rename, removal or
  deletion every reference. B decides for each: change it, list it as a breakpoint, or leave it out.
- **Unsupported breakpoints:** a breakpoint in a file that no dependency path connects to the files the plan
  changes.
- **Measured before wiring, on the 36 saved dev runs of B (baseline and fix_1-2), offline:**

| Rule | Fires in | Suggested | In the answer key |
| --- | --- | --- | --- |
| Every file using any symbol of a changed file | 36 runs | 300 files | 5 as breakpoints |
| Names from the change sentence, breaking edges only (kept) | 17 runs | 33 files | 28 (5 breakpoints, 23 files the full change edits) |
| Unsupported breakpoints (kept) | 3 runs | - | all flagged ones wrong |

**Why:** breakpoint precision fell to 54% with D-35, and missed consumers are B's main failure. Most suggestions are
files the full change edits, not core breakpoints: the core build stops at the first project that fails, so files
further downstream never compile there. The message therefore says "needs a change or breaks" and lets B choose.


### D-37 · Shared rule: check that the request's situation can happen · 2026-12-10 · Rejected after measuring (reverted)
One rule added to `BASE_INSTRUCTIONS`, so A and B get it alike: check that the situation the request relies on can
actually happen (for example which states a method accepts or refuses). If the code shown proves it cannot, or that
the goal is already met, answer no change (empty files, workflow and breakpoints) and explain why; otherwise plan
the change. An empty plan passes every answer check (D-35, D-36).

**Why:** on the trap `restock-on-cancel`, B planned the restock in every run: it followed how the code
connects but not the status guard on `Order.SetCancelledStatus`. The risk is that both approaches give up on real
changes, so the rule is measured on all dev cases, A and B, and reverted if the other cases lose more than the trap
gains.

**Result (dev, 3 runs per case, `evals/RESULTS.md` variant `rule`):** B (gpt-4.1) fell from 49% (`fix_3-4`) to 38%,
lower on the trap (33% to 0%) and on four of the other five cases. A (gpt-4.1-mini) went from 27% (`fix_1-2`) to 25%:
the trap rose from 17% to 33% and `rename-paid-event` fell from 55% to 31%. The rule was removed again, so the code is
back to D-36: B's current numbers are `fix_3-4`, A's are `fix_1-2`.

---

## Process

### D-22 · Commit only when the user asks · 2026-12-01 · Accepted
**Why:** after an unprompted commit, the user said: "don't commit anything unless I ask you to".

### D-23 · Update the design doc at the end · 2026-12-01 · Accepted
**Why:** the user's call. Done on 2026-12-10: the changes are laid on the submitted design doc as tracked
suggestions (insertions and deletions), so a reader sees what changed from the original.

---

## Upcoming improvements

- **Business rules in the graph:** record which states a method refuses (for example `Order.SetCancelledStatus`
  refuses Paid and Shipped orders) and show them in B's graph notes. On the trap `restock-on-cancel`, B follows how
  the code connects but not the rules on those connections, and a prompt rule alone made it worse (D-37).
- **A and B on the same model:** run A on gpt-4.1 as well, so the comparison separates retrieval from model size.
- **Hybrid search:** keyword plus vector search (for example Qdrant) if failure analysis shows missed exact
  identifiers.
- **LLM as judge** for what the sandbox key cannot check: workflow order and the explanation of a no-change answer.
- **The change-policy guardrail and adversarial cases** from the design doc: block risky diffs (removing auth,
  deleting or skipping tests, editing build scripts) and measure it on injection and harmful-request cases.
- **A larger eval set** with more runs per case, so differences between variants are clear of run-to-run noise.
