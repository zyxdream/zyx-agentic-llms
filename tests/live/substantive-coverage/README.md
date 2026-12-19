# Workspace-only substantive coverage

Two fresh one-prompt cases exercise discovery, original-source reading, consequence
assessment and delivery. `reviewer-checks.json` is evaluator-only: never upload it,
include it in prompts or feed its findings back to the controller. Only the five
allowlisted source files and the two unchanged prompts are model inputs. Obtain
explicit authorization for these inputs before upload preparation or live calls.

The legal filing assessment permits public primary-source research and supplies
an incomplete factual record. The general cutover assessment uses only supplied
original records. Neither prompt requires saved-draft review. No comparison,
judge or coached corrective turn is part of this suite.

For future agent-improvement runs, explicitly select GPT 6.1 with the catalog key
`openai-sol` in both preparation and browser execution; do not inherit the
browser's previous selection. Verify the resolved controller, analysis and writer
settings are `gpt-6.1-sol` before submitting a request. Freeze each arm using the
existing runner:

```sh
.venv/bin/python tests/live/suite_prepare.py tests/live/substantive-coverage --label baseline --model=openai-sol --cdp-port 64954
node tests/live/suite_browser.cjs /absolute/path/to/frozen-baseline run --model=openai-sol
.venv/bin/python tests/live/substantive-coverage/collect.py /absolute/path/to/frozen-baseline
```

Run each case once before production edits, then once after with identical inputs,
model settings and frozen feature settings, in fresh projects/conversations. Keep
input hashes and source identity for each arm. Do not silently rerun a failed or
successful case for a preferred result. Keep all frozen directories immutable.
New suite preparations record the configured repository-local database in
`database.json`; status and collection use that path in read-only mode. Older
suite directories without this record keep the status reader's historical path.
`collect.py` exports only the explicitly selected projects/runs using read-only
SQL; it excludes raw model responses/reasoning, credentials and account tables.

For each material expected issue, manually record the first observable recognition,
original passage returned, consequence assessment and treatment in the final
immutable Output. Search summaries do not count as original reads. Record valid
additional findings and unsupported additions, calls, errors, elapsed time and
tokens. A completed run or a citation list alone is not a semantic pass. If the
baseline already succeeds, report that no accuracy improvement was demonstrated.

This pack does not test general web reading, exhaustive legal discovery, UMI,
comparison performance or mandatory review. Source failures and unresolved gaps
must remain visible in the report.

## Recorded execution, 18 December 2026

The four specifically authorized requests completed with one unchanged prompt
each, exact source hashes and matching role settings. SubQ Savant 1.4 at high
effort handled the controller and writer; other roles retained the configured
OpenAI settings. No comparison or judge ran. Formal saved-draft review was not
selected in any run. The SubQ selection was incorrect for the user's intended
GPT 6.1 evaluation. These results do not establish GPT 6.1 performance, and the
later accepted-correction instruction follow-up has not received a live rerun.

| Case | Before elapsed | After elapsed | Before decisions | After decisions | After saved-context calls |
| --- | ---: | ---: | ---: | ---: | ---: |
| Legal filing assessment | 21.7 min | 32.2 min | 35 | 33 | 2 |
| General cutover assessment | 13.1 min | 6.3 min | 14 | 7 | 2 |

Both baselines already found the core expected issues. The revised legal writer
reported three consequential source/interpretation conflicts, and the final
draft qualified them. However, both revised initial successful writes were
title-only and required expansion; unsupported recommendations and a chat/Output
mismatch remain. The legal research record was not corrected after writer
feedback. This is partial mechanism confirmation, not a demonstrated overall
quality improvement or evidence that omission discovery is solved.

The legal browser observers expired before each legal request finished. SQL runs
continued; the browser later captured the same completed run identifiers without
another submission. Exactly four agent requests were made. All published one
agent version, and each published version matched its selected candidate.

Report: `artifacts/substantive-coverage-20261218/REPORT.md`. Frozen directories:
`artifacts/substantive-coverage-baseline-20261218-121322/` and
`artifacts/substantive-coverage-after-20261218-130935/`. The report identifies the
final read-only evidence exports and separates measured facts from assessments.

## GPT 6.1 L1 rerun after Group 2

One user-authorized L1 request completed through the signed-in browser on
18 December 2026. The prompt and two input files were unchanged; evaluator
expectations stayed outside the agent's context. Actual controller, analysis and
writer settings were `gpt-6.1-sol`, medium effort; other configured utility roles
remained `gpt-6-luna`. No product comparison or judge ran.

The run completed in 607.218 seconds with 58 controller decisions, a 136-word
chat handoff and 930-word Output. It published once without formal saved-draft
review. The full first candidate was followed by one focused edit. Core
citizenship findings reached the final work, and the state recommendation stayed
conditional on agreement, timing and filing checks.

Group 2's combined replacement feedback was exercised: one rejection identified
both missing prerequisites, followed by successful attach and resolve calls with
no intervening research. The three successful quotations already matched
literally; whitespace fallback was not triggered. No provider deadline or
accepted writer-to-registry finding correction occurred. Those paths retain
offline verification rather than new live confirmation. Nine source-access
failures remain a research-efficiency concern.

Frozen run and detailed evidence:
`artifacts/substantive-coverage-gpt61-feedback-20261218-145532/REPORT.md`.
There is no matched GPT 6.1 before-change run; the earlier SubQ results cannot
establish a causal improvement for this rerun.
