# Model comparison: current validation and remaining work

The December 13 S1 run completed with OpenAI GPT-6.1 and DeepSeek generators and
an OpenAI GPT-6.1 judge. Its 522,837 locally estimated input tokens fit the saved
919,952-token OpenAI judge allowance. This proves that execution path, not all
comparison providers or browser recovery cases. Private live evidence remains
under ignored `artifacts/comparison-s1-20261213-080915/`.

## Completed fixes

1. **Restore completed comparisons when reopening a conversation.** Resolved in
   this change. `GET /api/workspace/conversations/<id>` now returns a
   `comparisons` list of saved comparison summaries, newest first, independently
   of canonical chat history. When no run is active, the conversation view loads
   the newest completed comparison's detail and renders it again. Comparison
   results remain unpublished and unadopted; SQL stays the record.

2. **Show the selected Output and every judge call.** Resolved. Each completed
   generator exposes its Output draft alongside the response and generated files.
   Every saved judge call is listed with its scope, reversed ordering, token use,
   verdict, failure type and error, instead of only one successful call. Existing
   order and scope disagreement flags remain visible.

3. **Report temporary progress failures accurately and clear recovered errors.**
   Resolved. `backend/workspace_runs.py:guarded` logs the underlying
   `OperationalError` with a fixed message that contains no request data, and
   returns `code: progress_unavailable` with HTTP 503 rather than suggesting a
   migration. The frontend treats only 503 poll failures as temporary, keeps
   retrying, and clears the banner when the same error message recovers. The SQL
   cause still needs diagnosis before any database fix; SQLite locking is not
   established by the S1 exception.

4. **Adopt or discard a finished comparison.** Resolved. Each model's Output
   opens read-only in its own right-panel tab. A comparison whose generators both
   completed blocks new prompts, comparisons and Output saves until the user
   selects one result or discards it. Selection is immutable: the selected draft
   becomes Output and the response becomes one canonical turn; response-only
   results adopt the turn without changing Output. A changed Output since
   admission returns `comparison_output_changed` (409) and requires discarding and
   rerunning the comparison.

## Blocker for SubQ Snap on this S1 input

Snap has now been removed from the public judge choices and is rejected for new
comparisons. Already-saved Snap requests remain replayable. The measurements
below explain that removal; they do not describe a currently selectable judge.

The actual frozen S1 evidence was measured offline with the Snap request format:

| Scope | Estimated input tokens | Available allowance |
| --- | ---: | ---: |
| Combined | 522,765 | 389,120 |
| Response | 514,822 | 389,120 |
| Output | 514,910 | 389,120 |

All three exceed the allowance. No Snap provider call was made for this check.
Splitting does not solve the shared last-prompt size. Before paying for a Snap
test of this case, agree on further input reduction or a judge with sufficient
context. Do not silently truncate unique evidence or change the selected judge.

## Quality follow-up and recovered model behavior

- The S1 judge criticized confusing extraction-limit diagnostics in both final
  responses. `backend/workspace/comparisons.py:complete_generator` appends
  citation-review and reading-coverage information. Review these warnings against
  actual scope/coverage before deciding which are inaccurate or unnecessarily
  verbose. This is a quality concern; warning accuracy was not independently
  established by this test.
- DeepSeek supplied one nonexistent evidence artifact ID. Existing validation
  rejected it, the next completion succeeded, and the successful attempt's prompt
  was selected correctly. This is a recovered model tool-argument error, not a
  demonstrated framework defect.
- Two source URLs returned 404 and one source blocked access. These are retrieval
  limitations, not proof of invalid citations. Existing agent instructions require
  that distinction.
- Chrome's file-URL permission blocked a fresh upload. The test reused the
  hash-verified original prepared document in a fresh Sullivan conversation.
  Browser permissions were left unchanged.

## Verification of the current implementation

- Full offline backend: 1,512 passed, 20 skipped.
- Focused comparison/generator/judge checks: 132 passed.
- Frontend: 171 passed across 16 suites; production build passed.
- Whitespace checks passed.
- Paid S1: both generators and the OpenAI judge completed; selected responses and
  Outputs were unchanged, uploaded full text appeared once, all material
  references resolved, and the earlier completed DeepSeek result was preserved.

The four recovery, review and decision fixes above are implemented. The quality
follow-up and provider limitations below remain open.
