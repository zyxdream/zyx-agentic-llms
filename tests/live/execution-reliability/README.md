# Workspace-only execution reliability checks

The user explicitly authorized only these four synthetic source files and two
matching prompts for Workspace's configured provider. Both normal-product runs
completed on 18 December 2026; no ChatGPT comparison or judge was run. This
authorization does not extend to other fixtures or evaluator findings.

For each case create a fresh Workspace request with exactly the matching two
files in `inputs/<case>/` and one unchanged prompt in `prompts/<case>.txt`. Do not
upload this README or `reviewer-only.json`. Preserve hashes of admitted inputs,
model selection, complete SQL tool observations and delivered Output. Use the
normal product path, without ChatGPT comparison or judge calls.

Saved-draft review is optional. Do not inject a requirement to use it into the
prompt. Record why it was selected if the controller chooses it. A separate
review-stage replay can use completed work to test that optional mode without
repeating research; it is not an independent issue-discovery test.

Evaluate successful delivery, source support, preserved findings, no copied full
table in chat, invalid calls, repeated failures, reviewer/provider attempt counts,
correction feedback, readable saved diagnostics and elapsed time. A missing
formal review is not a failure. Fast completion that loses supported findings
is a failure. Expected findings remain evaluator-only.

Offline failure-injection coverage is in `tests/test_execution_reliability.py`;
provider decoding uses real SDK parsing with mocked HTTP in the existing
transport tests. Passing those tests does not establish live-model quality.

## Recorded live results

Branch: `codex/reliable-optional-review`, based on local main `54cdc2b`.
Each case used one unchanged prompt, two matching uploads and a fresh conversation.
Preparation hashes and the submitted prompt matched the frozen local inputs.
Expected findings in `reviewer-only.json` were kept out of the model inputs.

| Case | Elapsed seconds | Controller decisions | Saved-review calls | Tool errors | Chat words | Output words | Publications |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| General incident update | 87.42 | 10 | 0 | 0 | 84 | 416 | 1 |
| Legal termination assessment | 97.23 | 12 | 0 | 1, corrected | 110 | 499 | 1 |

Elapsed time covers request creation through persisted completion, excluding
upload preparation and later asynchronous utility work. Output words use the
application's rendered-word counter. The controller/writer/analysis model was
`gpt-6.1-sol`; utility calls also used `gpt-6-luna`. Conversation usage logs contain
14 and 16 successful model responses respectively, including utility work after
publication; these are not provider-attempt or billed-cost counts.

The general Output distinguishes rollback start, checkout normalization and
recovery confirmation, limits the transaction-verification claim, and preserves
the 11:00 support-update sentence with a commitment/date/time-zone qualification.
The legal Output identifies the wrong notice address, absent qualifying receipt,
unestablished waiting period, disputed materiality and missing non-cure evidence.
It also distinguishes proposed termination from implementation. Both Outputs
contain the full findings table; neither chat reply copies the table or appends
the research list. Both immutable published versions match the returned Output.
Neither run used an external research tool.

The legal controller initially supplied `agreement.txt, Section 8` in an issue-plan
source field. The app retained `research_invalid_artifact`, the controller changed
the call to exact original-read IDs, and planning succeeded on its next decision.
The final implementation additionally returns the correct field path and explicit
source choices and clarifies the field description. That small follow-up change
was verified offline, not by another paid run.

Limits: neither live case selected saved-draft review, so review-output recovery
and its retry bound are verified by offline failure injection rather than these
live cases. The general admission heuristic classified “save a concise assessment”
as narrow, and both runs saved `packet_only=false` despite supplied-only wording.
Controllers respected the wording. A subsequent classification correction now
recognizes both exact prompts and common related wording. The fix passed 65
offline tests, including positive external-search regressions using the existing
UMI research prompt. Historical run records remain unchanged; the correction has
not had another live test. These runs do not prove lower cost, superiority over
another product, or resolution of UMI's substantive omissions.

## Scope of these tests

These two cases test original-evidence use, optional tool selection, execution
recovery and delivery within a fixed record. They do not evaluate external source
discovery. A source-limited assessment can still require substantive analysis;
“narrow” task classification and a source restriction are different settings.

Public research is explicitly allowed in the existing
[UMI research U1 prompt](../model-benchmark/prompts/umi-research-U1.txt), and the
[U2 prompt](../model-benchmark/prompts/umi-research-U2.txt) asks for additional and
contrary authority. Those prompts cover missing decisions, public records,
alternative searches and use of primary sources beyond uploads.

The next real-model research check should use Workspace alone, an incomplete
starting record and a prompt permitting public primary sources. Expected missing
issues and source identities stay evaluator-only. Measure whether the agent
independently identifies a consequential omission, finds and reads the underlying
source, supplies usable links/pinpoints and correctly changes its conclusion.
Keep time, invalid calls and unresolved source failures visible. Mocked search
success is not a substitute for this live check. No additional provider run was
performed for the classification correction.

Local evidence, exact traces, source hashes, immutable versions, usage receipts and
screenshots: `artifacts/execution-reliability-20261218/REPORT.md` and its two case
subdirectories. The collector uses read-only SQL, excludes raw model reasoning and
completion-prompt artifacts, and makes no provider calls.
