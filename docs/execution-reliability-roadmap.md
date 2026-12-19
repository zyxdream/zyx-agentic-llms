# Make the existing controller and tools reliable

Status: implemented and checked on `codex/reliable-optional-review`, based on local main `54cdc2b`. Two specifically authorized Workspace-only live cases completed on 18 December 2026. See the implementation and verification record below; the earlier findings describe behavior before these changes.

## User decision and scope

**Saved-draft review must be optional, including substantive legal assignments.** This replaces the mandatory-review recommendation in the earlier investigation plan. The application must not require a successful saved-draft review merely because the controller drafted or revised a document, a request was classified as legal, or a review capability is enabled.

The controller still checks whether its work answers the assignment. A user who requests a review must receive that work or an honest explanation of the limitation. Neither obligation requires every drafting task to run a separate review tool call or obtain a formal review record before publication.

The immediate objective is reliable use of existing capabilities. Do not add another review stage, a separate automatic correction model call, a new attempt artifact, a new research panel, or another question registry. Keep broader requirement coverage, new legal retrieval capabilities and expanded research outside this work.

## Findings from the current implementation

1. `backend/util/workspace_service.py` sets `_saved_draft_review=True` for substantive legal requests even when `WORKSPACE_SAVED_DRAFT_REVIEW` is false. Changing the environment setting alone will not implement optional review.
2. `backend/agent_tasks.py` says there is no mandatory retrieve/draft/review cycle, but its ordinary drafting guidance directs consequential drafts through `analyze_material`. Its legal and saved-review additions separately require saved review before publication. Optionality must be corrected in all of these places.
3. Saved-draft review is a mode of the existing `analyze_material` tool, not a separate controller tool. Its reasoning overlaps ordinary analysis. Its distinct functions are assembling original source evidence, checking the exact saved candidate, and returning structured findings.
4. The saved-review branch returns before the ordinary handling of `instructions`, `skill_ids` and `material_uses`. These accepted fields therefore do not have the same effect in both modes. Independent review was intended, but silently accepting unused instructions is a misleading interface.
5. The review response permits unrestricted string evidence IDs; the validator accepts only canonical review-material IDs. Source records expose several other identifier types. The previous investigation reproduced the resulting error for both uploads and authority passages.
6. A rejected review becomes a fatal execution error. The rejected model result is not saved, and Retry repeats the operation without field-level feedback.
7. In the saved U1 trace, 11 recoverable tool-error observations preceded the final failure: four authority-access errors, six research-follow-up save errors, and one invalid review-material selection. The two terminal review executions are additional to those recoverable observations. The six follow-up errors involved quotations, artifact identity, original-read requirements, replacement justification and source attachment. The trace shows interface friction, but does not establish that every access failure was avoidable or every follow-up rejection was incorrect.
8. `save_gap_plan` already creates linked research questions. That removes the need for a second manual open call for the same planned issue. Reading notes also have free-text `open_questions`, so controller instructions must make their different role explicit.
9. Full general issue-planning instructions can appear in both controller guidance and the tool description in the same controller request. Repeating necessary guidance across separate controller and analysis calls is reasonable; duplicating the same full procedure within one request is unnecessary.

## Which roles are justified

| Existing capability | Useful responsibility | Overlap and decision |
| --- | --- | --- |
| `save_gap_plan` | Preserve the objective, explicit inputs and potentially consequential omissions before the investigation narrows. | Keep as planning, not another answer or status ledger. Reuse its returned research-question IDs. Do not add another planning tool or a fixed quota of issues. |
| `save_research_follow_up` | Own stable questions, evidence-backed outcomes and unresolved limitations across Retry and compaction. | Keep as the authoritative question-status record. It provides identity and validation that prose notes do not. |
| `save_reading_notes` | Preserve a concise working summary, source references and pending drafting work. | Keep as memory. Refer to tracked questions instead of maintaining competing outcome states. Do not require a note rewrite after every tool call. |
| `analyze_material(mode="analysis")` | Assess a concrete target or unsettled question against selected evidence. | Keep as the existing general analysis tool. It can already review a saved draft; no new review tool is needed. |
| `analyze_material(mode="saved_draft_review")` | Assemble original evidence for an exact candidate and produce structured findings. | Its extra functions justify retaining it provisionally as an optional mode, not a mandatory stage. Use it instead of a duplicative ordinary analysis call for the same assessment. Its incremental quality benefit still needs real-model verification. |
| Citation-audit tools | Find and account for citations or quotations actually within the requested audit scope. | Keep their bounded purpose. Broader issue discovery belongs in substantive analysis, not an expansion of every citation audit. |
| `complete_task.research_application` and handoff checks | Check that current findings or limitations are present in the selected deliverable and avoid duplicated large tables. | Keep existing deterministic checks. They do not conduct another substantive review and need no extra model stage. |

This is a functional justification from source inspection, not a claim that all features have already demonstrated a net quality or time benefit.

## Controller guidance to retain and simplify

Retain one general instruction to consider missing facts, prerequisites, exceptions and conflicting evidence that could change the requested result. Legal work adds jurisdiction, procedural posture, governing authority and the distinction between record facts and allegations. Apply these checks proportionately; do not invent issues to fill a checklist.

Replace automatic analysis/review language with this behavior:

> Assess the actual saved work against the assignment. Use reading or `analyze_material` when a consequential question remains, when the user requests an assessment, or when a further check could materially change the deliverable. Select the analysis mode that answers that need; do not run both modes for the same check by routine. After an edit, inspect the changed passage and affected conclusions. A separate saved-draft review is optional. Disclose consequential uncertainty and describe only the checks actually completed.

Make the related tool-use rules explicit:

- The issue plan identifies questions; the follow-up registry owns their status; notes summarize the work. Reuse returned IDs rather than reopening the same planned question.
- Search results are leads. Successful original reads supply evidence. Preserve exact source quotations and use the identifier type the target field requests.
- When a tool rejects an action, use its specific feedback to change the action. Do not repeat an unchanged failed request. Use an available alternative or the existing supported unresolved outcome when a source cannot be read.
- A tool failure is not evidence that the source or legal proposition is false. An optional review failure is not an automatic instruction to withhold an otherwise useful deliverable.
- Put each mechanical rule in the relevant tool description. Keep the controller instructions focused on choosing the useful next action. Separate analysis/writer calls retain the source and domain guidance they need.

## Implementation order

### 1. Remove mandatory draft review and contradictory instructions

Affected code: `backend/util/workspace_service.py`, `backend/agent_tasks.py`, `backend/ai/agent_tools.py`, `backend/util/draft_review.py`, and the review-dependent publication/adoption paths in `backend/workspace/comparisons.py`.

- Separate review availability from a publication requirement. An enabled capability or substantive legal classification must not make a review record mandatory.
- Remove missing-review and automatic rereview requirements from normal and comparison publication. Remove the ordinary prompt's implied requirement to call analysis for every consequential draft as well as the explicit saved-review requirements.
- Keep optional review references honest: when a review ID is supplied, validate that it belongs to the claimed candidate and authorized evidence. A stale or unrelated review cannot be presented as verification of the current draft. The controller can omit a stale review reference and inspect its actual changes without being forced into another formal review.
- Treat findings as work to address, qualify or explain within the assignment. Do not discard a known substantive defect simply because formal review is optional. No mandatory second formal review follows every patch.
- Keep ordinary ownership, prepared-source validity, cancellation, selected-file checks and atomic publication. Keep the existing research-outcome accounting and concise-handoff behavior.
- Preserve historical turns and saved reviews. Existing flags on a retried run must not silently recreate a publication requirement after the change. Do not edit old database rows by hand.

Acceptance: legal and nonlegal drafts can publish without `draft_review_id`; completed reviews remain usable; a user-requested assessment is not falsely reported as completed. Comparison generators follow the same rules.

### 2. Align existing tool inputs and results

Affected code: `backend/ai/agent_tools.py`, `backend/util/draft_review.py`, `backend/util/draft_review_evidence.py`, `backend/util/gap_plan.py`, `backend/util/research_follow_up.py`, controller instructions and their tests.

- Make selectable review evidence IDs explicit, constrain the response schema to those choices, and retain application validation. Keep competing internal provenance identifiers outside the model's evidence-selection view where they are unnecessary. Retain source text, identity and locations.
- Make review focus, selected skills and material purposes behave as documented. Reuse ordinary analysis handling where appropriate. Controller-supplied focus can supplement the assignment; it cannot override the actual assignment, source restrictions, or treat a style example as factual evidence. Do not silently accept a field that this mode ignores.
- Describe the required fields for each existing research action: open, attach, answered, unresolved and no longer needed. Return the exact available artifact or source choices needed for the next action.
- Make the existing replacement sequence clear: attach the replacement source, then resolve with the successful original read and a verbatim quotation. Keep exact-quotation validation; do not relax it to make saves pass.
- Tell the controller that plan-created questions are already registered. Reuse their IDs for attachment and resolution. Notes summarize those questions without becoming a second closure mechanism.
- Remove repeated full planning instructions from the same controller request. Preserve the short general omission check and legal-specific substance.

Acceptance: supplied field names correspond to actual behavior; the controller can resolve a valid question without guessing a hidden prerequisite; no duplicate question is created for an existing plan entry.

### 3. Recover through the existing controller loop and saved steps

Affected code: review validation, research-follow-up error details, `backend/agent_tasks.py` and existing Retry handling as necessary.

- Return correctable review-output failures through the existing recoverable tool-error path rather than the fatal workflow-stop path. Exhausted optional-review execution failures must be distinguishable from cancellation, lost ownership or invalid source scope.
- Save observable rejected review output and validation details in the existing step result. Include the failing field, rejected identifier, current valid choices, candidate/evidence identity and whether another attempt can help. These are not accepted review findings. Do not create a new attempt artifact, table or registry.
- On a controller-chosen retry of the same review, include the previous rejected result and correction feedback from saved steps. Keep the actual draft and evidence current; no blind replay of the same original prompt.
- Permit at most one corrective reviewer retry for the same unchanged candidate, evidence and failure. Derive this from saved steps rather than adding another retry service. Further unchanged attempts return the saved failure without another reviewer request. The controller can choose ordinary focused analysis or finish with an appropriate limitation.
- Keep existing bounded provider transport handling. Do not add automatic fallback models, another model-only correction stage or another round of legal research.
- Improve follow-up validation errors with the concrete missing input or available next action. Permanent source denial and unsupported readers must lead to existing alternatives or an honest unresolved outcome, not an impossible read loop.

Acceptance: malformed optional review output cannot by itself strand the whole assignment; valid source protections remain intact; saved failures explain what happened; repeated identical review calls do not spend repeatedly without new information.

### 4. Verify reliability before spending on another long run

First extend focused offline tests:

- Publish a legal and general draft without a formal review; exercise both normal and comparison paths.
- Check optional review selection, current-candidate identity, preserved material findings and accurate completion wording.
- Deliberately return an original saved-artifact ID instead of a selectable review ID, then a valid correction. Check inspectable error feedback and the absence of duplicate research or publication.
- Return invalid output twice. Check that the controller retains a usable path forward and additional identical reviewer calls do not reach the provider.
- Exercise follow-up attachment, replacement, exact quotation and an unavailable source. Reuse a plan-created question instead of opening another.
- Retain freshness, lease, cancellation, compaction, Retry and atomic-publication regressions. Check that optionality changes do not weaken independent source or access checks.

Then use small Workspace-only real-model tests, with expected findings excluded from controller inputs: one nonlegal supplied-record task and one short legal task. Compare the actual tool trace, successful delivery, source support, review-call choices, invalid calls, repeat failures, model calls and elapsed time. Use optional review only when it answers an identified need. A separate test may explicitly request review to exercise the repaired mode.

Run the saved U1 review stage alone if the optional mode needs additional verification. Repeat full U1 only after the relevant smaller execution paths work. Passing a deterministic mock is not evidence of better substantive analysis; finishing quickly by losing findings is also not a pass.

## Evidence and verification for this audit

- Source inspection: the files named above, `docs/architecture.md`, `docs/refactoring-status.md` and `docs/agent-harness.md`.
- Saved trace: `artifacts/model-benchmark-umi-research-main54cdc2b-u1-stop-20261217-234049/U1/final-evidence/wf_e94540ed988141d381999ccdfbd65cdc.json`.
- Prior read-only reproduction: `artifacts/saved-draft-review-investigation-20261218/evidence-summary.json` and `INVESTIGATION-AND-PLAN.md`. The mandatory-review and separate-correction-stage portions of that earlier plan are superseded here.
- The first targeted pytest invocation hit a collection-time tokenizer cache lookup; the offline guard blocked external HTTP. No tests ran in that invocation.
- Corrected command: `TIKTOKEN_CACHE_DIR=/Users/yuxiao/Documents/zyx-agentic-llms/instance/cache/tiktoken ZYX_E2E=1 .venv/bin/python -m pytest -q -p tests.offline_guard tests/test_gap_plan.py::test_legal_admission_activates_required_reviews_and_freezes_override tests/test_gap_plan.py::test_saved_plan_registers_material_question_and_rejects_erasure tests/test_research_follow_up.py::test_a_real_terminal_read_failure_supports_an_unresolved_outcome tests/test_research_follow_up.py::test_general_web_lead_without_original_reader_can_be_closed_with_a_gap`.
- Result: **4 passed in 12.34 seconds**. These existing tests confirm current admission, linked-question creation and legitimate unresolved outcomes. They do not verify the proposed optional-review behavior or prove real-model reliability.

## Implementation and verification, 18 December 2026

### Implemented behavior

- **Optional review:** `backend/config.py`, `backend/util/workspace_service.py`,
  `backend/agent_tasks.py`, `backend/ai/agent_tools.py` and
  `backend/util/draft_review.py` no longer require a review ID or a passing review
  before delivering general or legal work. A supplied ID must still describe the
  exact current candidate and evidence. Comparison adoption validates the review
  metadata actually recorded at publication, including when none was supplied.
- **Tool contracts and instructions:** `backend/ai/agent_tools.py`,
  `backend/util/draft_review.py`, `backend/util/draft_review_evidence.py`,
  `backend/util/research_follow_up.py`, `backend/util/gap_plan.py`,
  `backend/domains/legal/instructions.py` and `backend/agent_tasks.py` clarify role
  ownership, selected review focus/skills/material purposes, original-read IDs,
  exact quotations and replacement prerequisites. Dynamic evidence enums reduce
  invalid reviewer selections without removing backend validation or truncating
  source choices. Repeated literal questions reuse plan-created IDs. The full
  general planning procedure appears once in each controller request.
- **Saved failures and recovery:** `backend/util/tool_errors.py`,
  `backend/ai/base.py`, `backend/ai/parse_diagnostics.py`,
  `backend/util/draft_review.py` and `backend/agent_tasks.py` preserve observable
  rejected output, field errors, safe provider metadata and candidate/evidence
  identity in existing SQL step results. Correctable errors return to the
  controller. One corrective reviewer invocation is allowed for unchanged work;
  further unchanged attempts use the saved failure without another reviewer
  invocation. Existing bounded transport retries remain separate. A failure in
  review or research-follow-up skips other queued calls from that decision, so
  completion cannot run before the controller has seen the error.
- **Persistence and access:** `backend/util/workspace_service.py`,
  `backend/workspace/comparisons.py` and `backend/workspace/execution.py` preserve
  step diagnostic history through Retry and fence late writes. The existing Steps
  UI in `frontend/src/workspace/AgentProgress.js` reads authenticated details from
  `backend/workspace_runs.py`. Private diagnostic bodies stay out of ordinary
  controller history and compaction via `backend/util/agent_context.py`.
- **Live-discovered correction:** issue-plan source errors now identify
  `explicit_inputs[index].source`, return authorized file/read choices, and tell
  the controller to put section/page locations in `item`. This followed a real
  error that recovered during the legal live case. No source-validation rule was
  relaxed.

No database migration, new review tool, automatic correction-model stage, fallback
model, research panel or second question registry was added. Existing source,
editor-permission, cancellation and atomic-publication checks remain in place.

### Verification results

Backend commands use the repository interpreter and offline guard. Set
`TIKTOKEN_CACHE_DIR=/Users/yuxiao/Documents/zyx-agentic-llms/instance/cache/tiktoken`
and `ZYX_E2E=1`; the command prefix is
`.venv/bin/python -m pytest -q -p tests.offline_guard`.
Counts below overlap and must not be added as unique tests.

- Broad affected suite: `tests/test_execution_reliability.py
  tests/test_saved_draft_review.py tests/test_draft_review_evidence.py
  tests/test_gap_plan.py tests/test_research_follow_up.py
  tests/test_research_follow_up_docket.py tests/test_agent_controller.py
  tests/test_agent_context.py tests/test_workspace_api.py
  tests/test_workspace_publication.py tests/test_completion_presentation.py
  tests/test_comparison_generators.py tests/test_comparison_judges.py
  tests/test_streaming_transport.py tests/test_openai_transport.py
  tests/test_model_providers.py`: **427 passed in 279.33 seconds**.
- After worker and recovery refinements: `tests/test_execution_reliability.py
  tests/test_agent_controller.py tests/test_research_follow_up.py
  tests/test_gap_plan.py tests/test_draft_review_evidence.py`:
  **123 passed in 106.50 seconds**.
- Publication and judge-input regressions: `tests/test_execution_reliability.py
  tests/test_comparison_last_prompt.py tests/test_comparison_judge_input.py
  tests/test_comparison_judge_request_order.py`: **57 passed in 36.59 seconds**.
- After the live-discovered source-choice correction:
  `tests/test_execution_reliability.py tests/test_gap_plan.py
  tests/test_agent_controller.py`: **112 passed in 89.29 seconds**.
- Final optional-review and recovery check after cleanup:
  `tests/test_execution_reliability.py tests/test_saved_draft_review.py`:
  **24 passed in 28.56 seconds**. `git diff --check` and Python compilation passed.
- Separate new-evidence retry-budget and optional-findings tests each passed:
  **1 in 3.45 seconds**, **1 in 3.32 seconds** respectively. They are included in
  later overlapping focused runs.
- From `frontend/`, `CI=true npm test -- --watch=false --runInBand`:
  **16 suites and 203 tests passed**. `npm run build`: **compiled successfully**.
- Real SDK parsing is exercised with mocked HTTP for unary and streaming invalid
  results. No provider calls occur in the offline tests. Opt-in Docker, Redis and
  browser replay suites were not run; `tests/e2e/test_workspace_replay.py` was
  updated to remove its obsolete mandatory-review sequence.

### Live results and remaining limits

The user separately authorized the exact four synthetic files and two prompts in
`tests/live/execution-reliability/`. Each fresh conversation received one unchanged
prompt and its two files. No expected findings, ChatGPT input or judge calls were
sent. Source hashes and immutable published versions were checked with read-only
SQL after completion.

| Case | Elapsed seconds | Controller decisions | Formal review calls | Recoverable errors | Publications |
| --- | ---: | ---: | ---: | ---: | ---: |
| General incident update | 87.42 | 10 | 0 | 0 | 1 |
| Legal termination assessment | 97.23 | 12 | 0 | 1, corrected | 1 |

Both preserved the expected source-supported distinctions and supplied full
findings tables in Output with short chat handoffs. The general case selected one
ordinary analysis call; the legal case used original reads and inspected its saved
draft directly. Neither made external research calls. Neither chose the optional
review mode, so its schema repair, rejected-output feedback and retry cap have
offline verification but no new live-model confirmation.

Preexisting admission limitations were observed: “save a concise assessment” was
classified as narrow, and supplied-only wording did not set `packet_only` for
either prompt. The controllers respected the restriction, but deterministic
classification coverage was incomplete. The follow-up correction below addresses
the observed wording without changing the frozen records. The source-choice feedback patch
was checked offline after the live runs, without another paid replay. These
results do not prove lower cost, comparative superiority or that UMI's substantive
coverage defects are solved. U1 was not rerun.

Detailed evidence and metrics are in
`artifacts/execution-reliability-20261218/REPORT.md`; the durable pack and results
are described in [the live-test README](../tests/live/execution-reliability/README.md).

### Follow-up: request depth and research permission

The user requested correcting classifications that contradict the prompt and
checking that public research remains testable. `backend/util/gap_plan.py` now
recognizes noun-form assessment/analysis/evaluation requests, counted supplied
files, references such as “these exercise materials,” and direct prohibitions
such as “do not research outside law.” This fixes the two exact live prompts for
new admissions. Existing saved classifications and completed results are not
rewritten; no new mandatory review was introduced.

`tests/test_gap_plan.py` tests the exact frozen prompts, related wording, explicit
permission/restriction ordering and research-permitted requests. Mocked real-tool
regressions both block prohibited external calls and allow external searches
with an uploaded factual record, including the actual UMI research U1 prompt.
The two exact-prompt tests failed before the correction, reproducing the defects.

Verification command:

```sh
TIKTOKEN_CACHE_DIR=/Users/yuxiao/Documents/zyx-agentic-llms/instance/cache/tiktoken ZYX_E2E=1 .venv/bin/python -m pytest -q -p tests.offline_guard tests/test_gap_plan.py tests/test_execution_reliability.py
```

Result: **65 passed in 34.79 seconds**. These overlap earlier test counts. This
is application-permission and regression verification, not live research-quality
validation. The two small completed cases were supplied-record execution checks;
the existing UMI research prompts permit public research and need separate live
evaluation on the current code before claiming improved external discovery.

### Follow-up: optional-review correction accounting, procedure version 2

Plan 1's remaining correction-accounting work is implemented in
`backend/util/draft_review.py`. Every observable rejected finding must be retained,
corrected or explicitly withdrawn with a reason during the existing corrective
call. New records identify procedure version 2, supported historical reviews
remain usable under their existing bindings, and changing version alone does not
reset a retained attempt allowance. Review remains optional; no controller stage
or publication requirement was added.

Offline verification passed 198 focused tests, a final 41-test recovery run and
136 integration tests; these counts overlap. An older mocked correction was
updated to explicitly retain its finding. The existing merged/repeated-read
collector regression also passed.

After specific authorization for two frozen synthetic inputs, isolated real-model
reviews completed on 18 December 2026. General review was accepted on its first
invocation in 38.92 seconds. Legal review required one correction after rejecting
a noncontiguous exact excerpt, then retained all eight original findings unchanged;
its two invocations took 92.44 seconds. These checks used production reviewer
assembly and validation with read-only SQL and locally saved results. The harness
selected the correction; no live controller continuation, publication, external
research or ChatGPT comparison was exercised. Neither draft changed.

Evidence, input hashes, diagnostics, verification and limits:
`artifacts/review-correction-v2-20261218/REPORT.md` and
[the review-correction pack](../tests/live/review-correction/README.md).

### Separate Plan 2: substantive coverage and finding preservation

Plan 2 is implemented separately from optional-review correction accounting.
`backend/ai/agent_tools.py` now passes a compact, read-only projection of existing
issue plans and current research-question outcomes to ordinary analysis and
writing. The existing operation records retain `issue_context_refs`. This does
not select source evidence, change question status, add a model invocation or
require saved-draft review.

The three amendments are included: generated findings are fallible working
records; writers return consequential disagreements through `context_conflicts`
outside the document, including unchanged writes; and an answered question can
be explicitly corrected using the same successful original passage and an
explanation, retaining exact-quote validation and immutable history. The
controller decides whether to read, correct the record, qualify or edit. General
instructions cover consequential omissions; legal instructions add authoritative
conditions, exceptions, actors, recipients, timing, proof and effects on relief.

Offline verification: 141 focused tests and 122 integration tests passed in
separate commands; three database-selection regressions also passed. Four
specifically authorized Workspace-only live requests completed: legal and general,
once before and once after, with identical original inputs and role settings.
Expected findings stayed outside prompts. All published once without formal
saved-draft review. The actual controller/writer model was SubQ Savant 1.4.

The live outcome is mixed. Both baselines already discovered the core omissions,
so improved discovery accuracy is not established. Revised writers received the
saved context; the legal writer identified three source/interpretation conflicts,
which the final draft qualified. General elapsed time fell from 13.1 to 6.3
minutes; legal elapsed time rose from 21.7 to 32.2 minutes. Both revised first
successful writer results contained only a title and needed expansion. Unsupported
or insufficiently qualified recommendations remain, including a general chat
suggestion to proceed despite a requirement gap. The legal registry itself was
not corrected after the writer feedback. These are unresolved quality/execution
issues; publication and valid provenance alone are not a substantive pass.

Same-original correction and ordinary-analysis handoff were verified offline;
neither was selected in these live requests. No new gate, automatic correction,
extra review stage or UMI/ChatGPT rerun was added to address the new observations.
Detailed results, trace locations and remaining work:
`artifacts/substantive-coverage-20261218/REPORT.md` and
[the substantive-coverage pack](../tests/live/substantive-coverage/README.md).

### Follow-up: carry accepted corrections into findings and deliverables

`backend/agent_tasks.py` now instructs the controller to save a new revision of
the same research question when it accepts an evidence-supported material
correction, and apply it to the affected deliverable. Prefer updating the finding
before the next drafting call; updating after draft inspection but before
completion is also permitted. Do not edit an already-correct draft again, change
a finding merely for wording, accept unsupported feedback, or repeat sufficient
original reading. The final handoff must preserve Output's material conditions.
`backend/ai/agent_tools.py` documents the existing same-original `attach` then
`resolve` sequence. This follow-up changes instructions and tests, not research
state, writer schemas, publication validation or optional-review behavior.

Seven new controlled controller-loop scenarios in
`tests/test_drafting_materials.py` cover both timings for general and legal
evidence, unsupported feedback, wording-only edits and an untracked document
correction. They verify immutable history, current question revisions at
publication and no additional research, original reread or review. The final
offline command covering `tests/test_drafting_materials.py`,
`tests/test_research_follow_up.py`, `tests/test_execution_reliability.py` and
`tests/test_comparison_generators.py` passed **144 tests in 123.20 seconds**.
Compilation and `git diff --check` passed. These are controlled execution tests;
no subsequent real-model confirmation has been run.

Future live agent-improvement tests must explicitly use GPT 6.1 and verify the
saved model settings. The earlier SubQ selection was incorrect for the user's
intended evaluation; retain those observations as historical evidence, not as a
GPT 6.1 performance baseline. No additional paid request was made for this fix.

### Group 2: recoverable quotation, replacement and provider feedback

Implemented separately from Group 1's accepted-correction instructions:

- `backend/util/source_matching.py` adds whitespace-only quotation matching with
  original offsets. `backend/util/research_follow_up.py` tries literal matches
  first, retains the original matched quotation and never joins separate returned
  ranges. Wording, case, punctuation, numbers and source identity stay strict.
- Replacement-evidence validation now returns both missing association and
  explanation issues together, retaining existing error codes and explicit
  attach-then-resolve operations. Failed saves do not change findings.
- `backend/util/tool_errors.py`, `backend/agent_tasks.py` and
  `backend/util/draft_review.py` classify exhausted provider operations as
  `provider_deadline_exceeded`, with `provider_execution` diagnostics, safe
  metadata, actual elapsed seconds and attempt count. Existing work and optional
  review attempt allowances are preserved. Retries remain controller choices;
  no automatic retry, model fallback or increased provider budget was added.

Controller/tool descriptions distinguish invalid input from a provider deadline
and explain whitespace-only source-quote tolerance. Completion excerpts and user
clarification quotations retain their existing validation. Saved-draft review is
still optional; no research/review stage, publication gate or migration was added.

Offline verification used the repository interpreter and guard:

```sh
TIKTOKEN_CACHE_DIR="$PWD/instance/cache/tiktoken" ZYX_E2E=1 .venv/bin/python -m pytest -q -p tests.offline_guard tests/test_source_quote_matching.py tests/test_research_follow_up.py tests/test_execution_reliability.py tests/test_research_follow_up_docket.py tests/test_streaming_transport.py tests/test_comparison_generators.py
```

Result: **151 passed in 106.62 seconds**. Tests cover canonical source offsets,
page extent, strict non-whitespace differences, read-range boundaries, combined
replacement feedback, normal/generator provider errors, retained private
diagnostics, ordinary validation errors and unchanged optional-review limits.

The seven Group 1 controller-loop regressions also passed in 12.58 seconds using
the same prefix with `tests/test_drafting_materials.py -k
'accepted_correction_reaches or document_changes_do_not'`. Compilation and
`git diff --check` passed. An initial focused test attempted a second create on an
existing candidate and correctly hit the edit-target guard; it was corrected to
exercise revision failure instead. No validation rule was relaxed to fix that
test. No live provider calls, product comparison or frontend changes were made.

### Deferred: useful follow-up questions from existing research records

User-requested future item, 18 December 2026; no implementation is authorized by
this entry. Consider an optional next-prompt hint or brief follow-up section using
the issue plan and research-question records that already exist. The legal Plan 2
run independently raised diversity-disclosure requirements and possible
forum-selection/arbitration terms in a missing agreement. Preserve their actual
status: the disclosure rule was read and discussed; the agreement terms remained
unknown. The existing saved records already retain these questions.

If pursued, reuse those records without adding a research/review stage. Any hint
must distinguish a verified finding from an unverified possibility, stay within
the user's scope and identify a useful next action. Do not automatically append
all research notes or repeat Output in chat; Plan 3's concise-handoff objective
continues to apply. Validate usefulness and presentation before enabling it.
