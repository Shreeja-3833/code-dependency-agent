# Eval results

Written by `python -m cda.evals report --save --variant <label>`, one section per variant and case set, newest first.
Saving a variant again replaces its section. Raw runs are in `data/runs/` (git-ignored); the scoring rules are in
DECISIONS.md D-30 and D-32, the dev/test split in D-34. Accuracy is averaged per case first, then across cases.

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
