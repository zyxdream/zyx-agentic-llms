# Model comparison: current validation and remaining work

The December 13 S1 run completed with OpenAI GPT-6.1 and DeepSeek generators and
an OpenAI GPT-6.1 judge. Its 522,837 locally estimated input tokens fit the saved
919,952-token OpenAI judge allowance. This proves that execution path, not all
comparison providers or browser recovery cases. Private live evidence remains
under ignored `artifacts/comparison-s1-20261213-080915/`.

## Fix before broader browser testing

1. **Restore completed comparisons when reopening a conversation.**
   Current: `backend/workspace/routes.py` excludes comparison runs from canonical
   history, and the conversation response returns only `active_run`.
   `frontend/src/workspace/Workspace.js` restores only that active run. After a
   completed comparison releases its active slot, reloading or navigating away
   loses the displayed comparison, while SQL retains its results. Expected:
   completed comparisons remain discoverable independently of canonical chat
   publication or adoption. Expose saved comparisons separately and restore them
   in the UI. This finding follows the code paths and saved S1 terminal state;
   the terminal reload case was not exercised in the paid S1 browser run.

2. **Show the selected Output and every judge call.**
   Current: `frontend/src/workspace/ComparisonView.js` shows generator responses
   and files, but not the selected final Output. `verdictFor` selects just one
   successful judge call. Other successful scopes/reversed calls and individual
   failure reasons/token limits are hidden behind generic status messages.
   Expected: reviewers can inspect the actual selected deliverables and each
   saved verdict/failure, including disagreements. Add those views before using
   browser results to evaluate split comparisons, reversed comparisons or quality.

3. **Report temporary progress failures accurately and clear recovered errors.**
   Current: S1's comparison-status request returned 503 once while both
   generators continued. `backend/workspace_runs.py:guarded` catches
   `OperationalError`, suppresses the underlying exception and suggests database
   migrations. The frontend poll retries, but a successful poll does not clear
   the error banner. Reload recovered the display during S1. Expected: record the
   underlying exception without sensitive request bodies, distinguish a temporary
   status failure from a failed run, and clear only the recovered progress error.
   Determine the SQL cause before choosing a database fix; SQLite locking is not
   established by this run's suppressed exception.

## Blocker for SubQ Snap on this S1 input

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

- Full offline backend: 1,497 passed, 20 skipped.
- Final focused comparison/provider checks: 143 passed.
- Frontend: 138 passed across 14 suites; production build passed.
- Whitespace checks passed.
- Paid S1: both generators and the OpenAI judge completed; selected responses and
  Outputs were unchanged, uploaded full text appeared once, all material
  references resolved, and the earlier completed DeepSeek result was preserved.

These fixes are proposed follow-up work. The current commit records the existing
implementation and these limitations; it does not implement the fixes above.
