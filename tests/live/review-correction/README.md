# Isolated optional-review correction checks

This pack tests procedure version 2 against the saved general and legal
synthetic assessments from `../execution-reliability/`. It runs no legal search,
writer, controller, comparison or publication. Repeated/overlapping source reads
are covered by the offline collector regression; these two small live inputs
are not a large-evidence stress test.

`replay.py --prepare` reads the two explicitly selected completed runs through
SQLite read-only mode and `PRAGMA query_only=ON`. It invokes the production
review request builder with a capture-only provider replacement. This produces
a concrete `prepared-model-input.json` and its SHA256 without a provider call.
Inputs contain the actual saved draft, original assignment, authorized source
passages and current neutral review instructions/schema. Historical final
replies, evaluator findings, account records and credentials are excluded.

```sh
TIKTOKEN_CACHE_DIR="$PWD/instance/cache/tiktoken" .venv/bin/python tests/live/review-correction/replay.py general --prepare --output artifacts/review-correction-v2-20261218
TIKTOKEN_CACHE_DIR="$PWD/instance/cache/tiktoken" .venv/bin/python tests/live/review-correction/replay.py legal --prepare --output artifacts/review-correction-v2-20261218
```

Only after explicit authorization for these exact frozen inputs, use `--run`
instead of `--prepare`, with `--authorized-input-sha256` copied from each manifest.
The runner refuses the first provider call if the current input differs. The
prior fixture authorization for other prompts is not reused implicitly.

The runner uses the production `draft_review.analyze`, model helper and review
validators. Accepted results and diagnostics are written to a new local results
directory rather than application SQL. The harness may choose one correction
after a retryable failure, supplying the saved receipt through an in-memory
attempt-history adapter. This is an isolated reviewer-stage replay, not evidence
that the controller chose the correction or that worker/Retry/publication paths
worked live. Those paths have separate offline regressions.

Report first-attempt validity, actual reviewer invocations and transport attempts,
correction accounting, latency and substantive findings separately. A valid
identifier or accounting list is not proof of a correct substantive conclusion.
Never edit the draft, force a passing review or silently rerun an unsuccessful
case. Both frozen preparations currently exist; live results must be reported
from the actual timestamped result directories.

## Recorded run, 18 December 2026

The user specifically authorized both frozen inputs. Both isolated reviews
completed using `gpt-6.1-sol` medium, without changing application SQL or drafts.

| Case | Reviewer invocations | Provider attempts | Seconds | Result |
| --- | ---: | ---: | ---: | --- |
| General incident assessment | 1 | 1 | 38.92 | Accepted; 8 findings |
| Legal termination assessment | 2 | 2 | 92.44 | Accepted after one correction; all 8 findings retained unchanged |

The legal first result joined two table passages into one noncontiguous exact
excerpt. Validation retained the rejected result and named
`plan_dispositions[0].draft_excerpt`. The correction used a real contiguous draft
sentence and explicitly accounted for every original finding. Both initial
requests matched the approved canonical JSON input hashes. No additional rerun
was made. The original drafts and publication counts were unchanged.

The reviewer judged both saved assessments substantively useful with existing
qualifications. This is not independent proof of legal correctness or an edit
quality test. The general review noted that the separate chat handoff was outside
its materials; it did not assume that the handoff was missing.

Evidence and limits: `artifacts/review-correction-v2-20261218/REPORT.md`,
`live-verification.json` and each case's timestamped results. Live withdrawals,
large evidence lists and public-source discovery were not tested. SQL/worker
recovery and comparison-generator parity are covered offline, not by this
read-only stage replay.
