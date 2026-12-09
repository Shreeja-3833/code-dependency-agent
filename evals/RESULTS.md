# Eval results

Written by `python -m cda.evals report --save --variant <label>`, one section per variant and case set, newest first.
Saving a variant again replaces its section. Raw runs are in `data/runs/` (git-ignored); the scoring rules are in
DECISIONS.md D-30 and D-32, the dev/test split in D-34. Accuracy is averaged per case first, then across cases.

<!-- variant:rule set:dev -->
## rule · dev · 2026-12-10

Models: A `gpt-4.1-mini`, B `gpt-4.1`. Cases: 6.

Shared rule: check the request's situation can happen (D-37), A and B

| Approach | Model | Cases | Runs | Accuracy | Breakpoints acc | Breakpoints P / R | Code files acc | Code files P / R | Bumps right | Latency | Tokens in |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| B | `gpt-4.1` | 6 | 18 | **38%** | 33% | 42% / 60% | 44% | 67% / 62% | 89% | 30 s | 88,927 |
| A | `gpt-4.1-mini` | 6 | 18 | **25%** | 25% | 40% / 17% | 26% | 80% / 32% | 94% | 15 s | 7,368 |

Accuracy per case:

| Case | B | A |
| --- | --- | --- |
| `buyer-contact` | 28% | 9% |
| `filter-orders-by-status` | 42% | 25% |
| `rename-orderid` | 54% | 14% |
| `rename-paid-event` | 61% | 31% |
| `rename-picturefilename` | 46% | 40% |
| `restock-on-cancel` | 0% | 33% |

<!-- variant:fix_3-4 set:dev -->
## fix_3-4 · dev · 2026-12-10

Models: B `gpt-4.1`. Cases: 6.

B only: graph checks for missed impact and unsupported breakpoints (D-36), on top of D-35

| Approach | Model | Cases | Runs | Accuracy | Breakpoints acc | Breakpoints P / R | Code files acc | Code files P / R | Bumps right | Latency | Tokens in |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| B | `gpt-4.1` | 6 | 18 | **49%** | 50% | 52% / 80% | 47% | 66% / 68% | 83% | 26 s | 79,581 |

Accuracy per case:

| Case | B |
| --- | --- |
| `buyer-contact` | 42% |
| `filter-orders-by-status` | 53% |
| `rename-orderid` | 60% |
| `rename-paid-event` | 60% |
| `rename-picturefilename` | 44% |
| `restock-on-cancel` | 33% |

<!-- variant:fix_1-2 set:dev -->
## fix_1-2 · dev · 2026-12-10

Models: A `gpt-4.1-mini`, B `gpt-4.1`. Cases: 6.

Answer checks for paths and package bumps (D-35), A and B

| Approach | Model | Cases | Runs | Accuracy | Breakpoints acc | Breakpoints P / R | Code files acc | Code files P / R | Bumps right | Latency | Tokens in |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| B | `gpt-4.1` | 6 | 18 | **43%** | 44% | 54% / 80% | 42% | 64% / 62% | 83% | 26 s | 74,389 |
| A | `gpt-4.1-mini` | 6 | 18 | **27%** | 25% | 40% / 23% | 29% | 83% / 35% | 83% | 13 s | 7,343 |

Accuracy per case:

| Case | B | A |
| --- | --- | --- |
| `buyer-contact` | 29% | 9% |
| `filter-orders-by-status` | 58% | 25% |
| `rename-orderid` | 47% | 17% |
| `rename-paid-event` | 63% | 55% |
| `rename-picturefilename` | 59% | 40% |
| `restock-on-cancel` | 0% | 17% |

<!-- variant:baseline set:dev -->
## baseline · dev · 2026-12-09

Models: A `gpt-4.1-mini`, B `gpt-4.1`. Cases: 6.

A and B as of D-28: no answer checks yet

| Approach | Model | Cases | Runs | Accuracy | Breakpoints acc | Breakpoints P / R | Code files acc | Code files P / R | Latency | Tokens in |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| B | `gpt-4.1` | 6 | 18 | **41%** | 45% | 63% / 77% | 36% | 61% / 56% | 23 s | 67,390 |
| A | `gpt-4.1-mini` | 6 | 18 | **22%** | 16% | 33% / 19% | 27% | 83% / 33% | 13 s | 4,641 |

Accuracy per case:

| Case | B | A |
| --- | --- | --- |
| `buyer-contact` | 41% | 9% |
| `filter-orders-by-status` | 62% | 25% |
| `rename-orderid` | 43% | 17% |
| `rename-paid-event` | 59% | 39% |
| `rename-picturefilename` | 40% | 40% |
| `restock-on-cancel` | 0% | 0% |
