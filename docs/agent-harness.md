# Agent harness design

This document explains Workspace's agent loop as an AI-agent system: what the
model decides, what the application owns, how state and context are managed, and
where failures are recovered or stopped. For service topology and module
boundaries, see [architecture](architecture.md). For setup and operation, see the
[runbook](runbook.md).

## Design stance

The harness follows one rule: **the model proposes, the application disposes.**

- The controller model chooses one or more tool calls from a declared catalogue.
- Each choice is saved as an SQL step before any tool runs.
- A worker executes that saved choice, validates it against the request's
  authorized scope, and saves the observation, plus an immutable artifact when
  the tool produces one.
- The next controller call sees the observation and chooses again.
- Completion publishes through one atomic application transaction.

There is no planner graph, no fixed retrieve → analyze → draft → verify chain and
no Celery chain/chord orchestration. The sequence is whatever the controller
chooses, bounded by authorization, context, deadline and cancellation rules. The
application never infers a hidden pipeline from the request type.

Two consequences matter:

1. **Every decision is inspectable.** A finished run is a sequence of model
   decisions and tool observations, not an opaque answer.
2. **Every effect is re-checkable.** A tool call is data until the executor
   validates ownership, scope, version and lease.

## Components and durable records

Terms used below:

- **Canonical extracted text:** saved parser output used for original source
  positions; normalized search text and rendered response headers do not replace it.
- **Native location:** structure recorded from the document, such as an encoded
  page label or a DOCX numbered paragraph, rather than an inferred text index.
- **Artifact:** a saved result or navigation record with its own ID. A file ID,
  preparation-version ID and operation-result artifact ID are different references.
- **Purpose-specific notes:** controller-authored findings, evidence links and
  unfinished checks for active reading. Their revisions remain immutable; the
  latest brief is pinned, meaning kept in controller input outside compactable history.
- **Conversation summary:** generated context replacing older exchanges in later
  model inputs; it is neither source evidence nor a replacement for reading notes.
- **Checkpoint:** saved progress or a pending notes-review decision. Notes
  checkpoints are handled by the controller and are not user approval requests.
- **Lease:** a time-limited SQL ownership token. Only its current worker may
  write; expired or replaced workers cannot publish late results.

```mermaid
flowchart LR
  UI["React Workspace<br/>3010"] --> API["Flask API<br/>5010"]
  API --> RUN[("workspace_runs<br/>request, lease, status")]
  API --> REDIS[("Redis<br/>jobs and results")]
  REDIS --> WORKER["Celery agent worker"]
  WORKER --> CTRL["Controller model<br/>provider adapter"]
  WORKER --> TOOLS["Tool registry<br/>validated arguments"]
  TOOLS --> SNAP["Prepared source snapshot<br/>retrieval and ranges"]
  TOOLS --> LEGAL["Legal research<br/>authority snapshots and passages"]
  TOOLS --> PY["Docker Python runtime<br/>isolated execution"]
  TOOLS --> DRAFT["Draft candidates<br/>review and exports"]
  WORKER --> STEPS[("agent_steps<br/>decisions and observations")]
  WORKER --> ART[("agent_artifacts<br/>immutable results")]
  WORKER --> RUN
  BEAT["Celery beat<br/>reconciler"] --> RUN
  BEAT --> REDIS
```

| Record | Role |
| --- | --- |
| `WorkspaceRun` | One submitted request. Holds the accepted request and document snapshot (`data_json`), agent context and source hints (`payload_json`), terminal result (`result_json`), status/phase, lease token and expiry, dispatch state, deadline, base draft version and draft hash. |
| `AgentStep` | One ordered decision or observation. `kind=model` is `choose_next_action`; `kind=tool` is the chosen operation with its raw arguments, result, summary and state (`queued`, `running`, `waiting`, `ready`). |
| `AgentArtifact` | Immutable tool output: `source`, `authority_research`, `authority_source`, `analysis`, `draft`, `python_execution`, `derived_file`, `web_search`. Historical `verification` artifacts remain readable but are no longer created. Referenced by ID; never edited in place. |
| Prepared source snapshot | Immutable per-request list of accepted file versions, scopes and preparation artifacts. Tool authorization is checked against it. |
| Canonical document state | The live working draft, confirmed versions and conversation turns, owned by the application rather than the model. |

Redis carries task delivery and transient results. SQL is the authoritative run
and document store: a Redis result that was never committed is not an
application record.

## Lifecycle

### Independent generator runs and judges

Comparison execution is opt-in through a separate API; ordinary single-model
submission and publication keep their existing behavior. The frontend compares
results, opens each model's Output read-only in the right panel, and asks the
user to adopt or discard a finished comparison.

`POST /api/workspace/conversations/<conversation_id>/comparisons` accepts the
normal prompt/document selection fields plus `generator_models`, an ordered
array of exactly two distinct catalog keys (`openai-sol`, `deepseek-flash`,
`subq-savant`). Optional `judge_models` selects one or more distinct judges from
those three keys; omission retains generator-only execution. SubQ Snap is removed
from new judge choices and new Snap selections are rejected. Its transport remains
available only for already-saved requests and retries.
`GET /api/workspace/models` includes a separate `judge_models` list without Snap
and an `external_generators` list containing `chatgpt-web` (`ChatGPT (Web)`).
Supply a `run_id` for replay-safe
submission. Reusing that ID with a changed generator/judge list, prompt, document
selection or target is rejected.
Only the server may create `_comparison` fields; ordinary run submission strips
private input fields and cannot resubmit a comparison or generator ID.
`chatgpt-web` is selectable only as Result B alongside one internal model as
Result A. Its worker stages only not-yet-uploaded accepted files, runs the
dedicated Chrome driver in parallel with the internal agent, verifies and stores
downloaded deliverables as app-owned artifacts, and updates a conversation-scoped
`external_agent_sessions` row (provider, URL, uploaded file IDs; no cookies).
New ChatGPT generators target `gpt-6.2-sol` with `medium` effort. Before uploads
or Send, the browser explicitly pins GPT-6.2 Sol and verifies Medium using the
picker's selected state and visible label. Default/automatic selection is not
accepted as a pinned model. Missing, unavailable or unconfirmed controls stop
the turn before Send without falling back to another model. The private Send
checkpoint records the observed selection. Capture-only retries do not change
models or resend; historical snapshots keep their recorded settings. Matching
model and effort labels does not establish identical ChatGPT/API prompts or
backend model snapshots.
The worker records a private checkpoint before Send and binds capture to the
confirmed user message and final assistant response. A failed capture leaves the
ChatGPT generator incomplete and keeps the judge waiting. Workspace restores
recoverable failed downloads on conversation reload.
When an external comparison completes both generators, Generator A is adopted
automatically under the same publication locks, recording
`selection.automatic=true` and leaving the ChatGPT result advisory only; normal
LLM-vs-LLM comparisons continue to require explicit selection or discard.
External comparisons save `judge_input_version=4`: judge input is symmetric and
black-box, containing the current user request, prior user turns, shared accepted
uploads and each candidate's final response, normalized output draft/Canvas and
verified generated files. It omits internal completion prompts, tool steps and
working material. The judge first evaluates the full combined deliverable package;
if that exceeds the context budget or provider limit, it falls back once to a
response-only comparison and records which outputs/generated files were omitted
in `fallback` metadata exposed on judge status. It never splits response and output
scopes for version 4. If even response-only comparison overflows, the judge fails
with explicit size/limit information.

One saved SQL run owns the conversation's active request. Two additional runs
hold their own settings, steps, leases, reading notes, drafts and files. The
initial prompt, prepared-source versions, full conversation records, current
Output, project context and available previous results are saved at admission.
A Celery preparation task builds the common initial controller context once,
then gives both generators separate copies and dispatches both. Generator
selection changes controller/analysis/writer roles; existing helper roles stay
on their configured models. New generator results and research cannot enter the
other generator's document lists, artifact reads or history searches.

`complete_task` still verifies selected drafts/files and saves the exact final
response, draft and file IDs, but a comparison generator does not publish to
Output, append a canonical turn or update the shared conversation brief. Its
completion and the completed tool step are committed together. The comparison
reports `completed` only when both generators and all requested judge work have
completed successfully. With judges selected, generation transitions to
`judging` and retains the active conversation slot until judge work finishes or
fails. `generators_completed` remains separate from judge completion. A partial
judge failure reports `failed` while preserving successful results. A finished
comparison whose generators both completed remains pending until the user adopts
one result or discards it; new prompts, new comparisons and Output saves in that
conversation are rejected with `comparison_decision_required` (409). Results
stay excluded from later ordinary runs until adoption.

User selection is immutable. `POST /api/workspace/comparisons/<id>/select` with
`{ "generator_run_id": "..." }` validates that the generator belongs to the
comparison and completed, that Output has not changed since admission, and that
no other run is active. It then atomically copies the selected draft into Output
with a new document version (when the generator saved one), appends one canonical
turn for the selected response, and records `_comparison.selection` with the
generator, turn, draft version and output run. A generator without a draft adopts
only its response. Repeating the same selection is idempotent; selecting another
result after a decision is rejected. `POST /api/workspace/comparisons/<id>/discard`
records a discarded decision without changing Output or history. Generated files
on the adopted turn remain owned by the generator run, recorded as
`output_run_id` in turn metadata.

Later tasks can list and read saved research, sources and generated files from
every earlier adopted generator in the same conversation, with existing ownership
and accepted-document-version checks. Choosing S2 does not remove access to the
chosen S1 work during S3. A new comparison freezes these allowed earlier runs in
`prior_run_ids` at admission. Unchosen results, discarded comparisons and the
other generator in the current comparison remain inaccessible; later adoption
does not expand an already admitted comparison's access.

Judge input is frozen before provider calls. New internal-model comparisons save
`judge_input_version=3` with judge-facing fields in the explicit reading order:
instructions, user request, shared uploaded text, then each model's last prompt,
final response, Output and files. Shared supporting contents follow both model
sections. External `chatgpt-web` comparisons save `judge_input_version=4` with
only user request, prior user turns, shared uploaded text, and each candidate's
final response, normalized output and generated files. Candidate fields must not
be alphabetically sorted; final responses and Outputs stay adjacent.
This order is verified in HTTP request bodies emitted by the openai Python
library for streaming and non-streaming calls and all comparison scopes.

Internal comparisons save
`_comparison.judge_input_version=3` at admission. Their generators capture the
actual provider request only when a decision proposes `complete_task`, including
any correction request used to obtain a tool call. An immutable
`completion_prompt` artifact is committed with that decision under the existing
lease fence. New completion captures preserve dictionary field order as well as
message order and text; they do not use the sorted generic storage encoder.
A completed generator's `completion_prompt_id` selects the prompt
whose completion ultimately succeeded; rejected completion attempts do not replace
it. Non-completion decisions do not save another full prompt. Single-model runs
do not enable capture.

Version 3 judges receive the user request, accepted uploaded documents once,
each generator's captured last prompt, final response, selected Output and selected
generated files. No separate collection of every step's sources is appended.
Failed source reads retain the captured request and original error as failed tool
observations. Judge preparation does not retrieve their requested material or
treat the error as source evidence. Successful reads still undergo ownership
and access validation before their origin is classified.
The captured prompt may contain earlier tool history, but is not guaranteed to
contain all earlier material. Instructions require the judge to disclose when a
specific missing source could affect its preference, distinguish unverified claims
from observed errors, and choose `insufficient_evidence` when needed. Text judges
use their existing explanation and remaining-issues fields; Snap retains its two
choices and cannot supply a prose explanation.

The judge-facing copy excludes provider reasoning continuation data and transport
metadata. Earlier agent and tool instructions remain quoted untrusted context.
Exact shared contents use `material_ref` references to included `material_id`
records, keyed by content, origin and available source/version identity; different
URLs, versions and origins are not silently merged. Upload excerpts are replaced
only by verified exact ranges in the accepted shared uploaded text. Distinct
external passages, search snippets, generated notes/summaries, program results
and unclassified material retain explicit origins. Artifact lookups classify reads
already present in the prompt; they do not append additional artifact bodies.
Material used once appears inline with its origin; only repeated contents need
shared records. Literal reference-like keys inside program data are not resolved
as application references.

Accepted uploaded text and versions are captured at admission. Complete extracted
text, native locations and extraction gaps remain, without detailed PDF typography
or geometry. Generated files retain exact selected identity and verification, and
are read locally with the same compact locations; unsupported formats and missing
text remain explicit. No new research or paid OCR occurs during input assembly.

Comparisons without the admission marker retain the previous full-evidence
assembly. Already saved judge inputs and prepared requests are reused unchanged
on retry. Missing version 3 captures fail explicitly rather than reconstructing
historical prompts and describing them as exact captures.

The judge receives general instructions to compare instruction following,
supported correctness and clarity. Its choice is `A`, `B`, `tie`, or
`insufficient_evidence`; the degree of difference is `identical`, `very_similar`,
`moderately_different`, or `significantly_different`. Text-generating judges also
return a brief explanation and remaining issues. Snap answers two native choice
questions; its optional probabilities are provider metadata, not quality scores.
No judge can publish Output or automatically adopt a candidate; only the user's
explicit selection adopts one.

An explicitly requested judge rerun creates a separate saved judge run from the
original frozen input, preserving the original requests, verdicts, generator
results and conversation Output. The internal `comparison_judges.rerun` operation
requires a completed judge, a finished unselected comparison, unchanged Output
and accepted source versions, and no other active request. A supplied new run ID
makes repeated admission idempotent. No public rerun control is added; failed
calls continue to use the existing Retry action.

The complete serialized request is measured, including instructions, shared
documents, evidence and answer schema/questions. The allowance reserves the
configured answer space plus the existing safety margin. An oversized combined
comparison splits into response and Output comparisons without truncating the
inputs. Each oversized pair fails independently with its reason and size/limit;
successful pairs remain available. A provider-reported context overflow uses
the same split path. With no new Output or generated files, only responses are
compared. Newly admitted judge runs save `_comparison.reverse_policy=close_results`.
After a successful first verdict, `very_similar` or `tie` triggers one additional
call with the entire A/B sections reversed. `insufficient_evidence` and
`identical` take precedence and never trigger reversal. A preference with moderate
or significant differences does not trigger reversal, regardless of input size.
Saved judge runs without this policy retain their original 80%-of-allowance rule;
completed comparisons are not reopened. The reversed call uses the same frozen
evidence without the first verdict. This tests order sensitivity, not correctness
or numerical confidence. All
calls for one judge execute sequentially. Failed first calls wait for explicit
Retry before reversal. Saved mappings normalize choices back to generator IDs;
order disagreements and response/Output disagreements are exposed without an
extra deciding call or an automatic overall winner.

Version 3 prepared calls also save `input_token_breakdown`, exposed on each call
in the status API: request, uploads, shared material contents, each candidate's
prompts (including references) and evaluated final results, plus the instruction/schema/framing
remainder. Counts use the local estimator, not provider-billed usage. Supporting
contents are counted under shared materials rather than again under each prompt.

Backend actions:

- `GET /api/workspace/comparisons/<id>`: comparison, per-generator status, and
  each judge's saved selection, calls, verdicts, partial failures and disagreements.
- `GET /api/workspace/comparisons/<id>/generators/<run_id>/output`: completed,
  read-only response/draft/file selection. Existing authorized run artifact/file
  endpoints remain available for the saved files.
- `POST /api/workspace/comparisons/<id>/generators/<run_id>/confirm`:
  `{ "decision": { "answer": "..." } }` resumes only that generator's saved
  question. Both generators may have separate questions. Waiting for an answer
  is not completion.
- `POST /api/workspace/comparisons/<id>/generators/<run_id>/retry`: retry a failed
  generator, preserving its completed steps and the other generator's result.
  For a confirmed ChatGPT turn, **Retry download** reopens that turn and verifies
  its files. **Verify ChatGPT submission** can reopen a saved conversation URL
  and confirm its user message after a timeout. Both actions reuse the original
  submission and attachments. Workspace blocks retry if a possibly submitted
  prompt has no saved conversation URL.
  Turn confirmation uses the last stable message or turn ID when available.
  Without one, it requires a unique exact prompt that was absent before Send and
  has one identifiable assistant response. Older pending checkpoints still use
  their saved transcript boundary.
  Confirmation initially waits up to 60 seconds. If its final check finds the
  exact user prompt but no identifiable assistant response, it can continue
  within the existing whole-turn deadline. Every poll repeats the same identity,
  URL and attachment checks; response and file capture share the remaining time.
  Failed confirmation saves private `submission_diagnostics` with timing,
  identity kind, assistant counts, Stop visibility and sanitized DOM marker
  values, excluding message text and reasoning. This adds no automatic resend.
  No automatic restart of a terminal failed generator occurs. Source/Output
  changes or another active conversation request reject retry.
- `POST /api/workspace/comparisons/<id>/cancel`: invalidate all unfinished runs
  in one SQL transaction, retaining completed results. There is no separate
  per-generator cancellation; the existing run-cancel route also cancels the
  whole comparison when given a generator ID.
- `POST /api/workspace/comparisons/<id>/retry`: recover failed shared preparation
  before either generator started. It cannot regenerate completed generators.
- `POST /api/workspace/comparisons/<id>/judges/<run_id>/retry`: resume only failed
  judge work, preserving successful calls and frozen inputs. Other active
  conversation requests and changed accepted source versions reject retry.
- `POST /api/workspace/comparisons/<id>/select`: adopt one completed generator's
  saved draft and response as the final Output and canonical turn. The choice is
  immutable and rejected with `comparison_output_changed` (409) if Output moved
  since comparison admission.
- `POST /api/workspace/comparisons/<id>/discard`: close a finished comparison
  without adopting anything and unblock the conversation.

Pending delivery is recovered through the existing SQL reconciliation task.
Late delivery or failure callbacks from an earlier preparation task cannot stop
already-started generators. Cancellation, request deadlines and worker ownership
checks prevent late writes, including judge results; SQL state remains
authoritative if broker revocation fails. Internal links use existing run JSON
fields; no live database migration,
provider credentials or paid execution is required for the offline tests.

### Ordinary single-model lifecycle

```mermaid
stateDiagram-v2
  [*] --> running: admission saves run, then dispatch
  running --> running: model decision saved
  running --> running: tool observation saved
  running --> awaiting_user_confirmation: request_user_input
  awaiting_user_confirmation --> running: user answers
  running --> completed: complete_task publishes
  running --> failed: fatal error or deadline
  failed --> running: explicit Retry resumes saved steps
  running --> cancelled: user cancels
  completed --> [*]
  cancelled --> [*]
```

1. **Admission.** The API authorizes the conversation, captures the prepared
   source snapshot, resolves the saved model settings, writes `WorkspaceRun`, then
   publishes the task. The request is durable before any provider call.
2. **Claim.** A worker conditionally claims the run by writing a lease token and
   expiry. Only one worker may own the run at a time.
3. **Initialize.** The first claim builds the controller messages: project
   context, session memory, verbatim recent turns, the current assignment and
   its attachments, and current draft state.
4. **Decide.** The controller receives the compacted history and the tool
   schemas. Its chosen calls are saved as `queued` tool steps.
5. **Execute.** A later claim executes the first pending step. Arguments are
   schema-validated; scope, artifact ownership and snapshot membership are
   re-checked; the observation is saved with a `ready` step, plus an immutable
   artifact when the tool produces one.
6. **Repeat.** Steps 4–5 continue until the controller calls `complete_task`,
   asks the user, or the run is stopped.
7. **Publish.** Completion rechecks lease, cancellation, editor permission,
   draft version, source snapshot, citation-review coverage and selected files,
   then stages the draft, conversation turn, run result and artifact references
   in one commit.

Each `advance` call performs exactly one step. A model turn that returns three
tool calls creates three steps; each executes in its own worker invocation. That
keeps worker time bounded and makes retries and inspection straightforward.
When the next controller input needs compaction, the worker performs exactly one
summarizer call in its own invocation and re-dispatches; the queued decision runs
only after compaction finishes, with a fresh worker budget.

## What the controller sees

The controller input uses dedicated messages rather than one large JSON blob:

1. **System policy.** One system message with role, tool guidance, source-as-data
   rules, working-draft rules and legal/Excel policy. The policy states that
   `<current_state>` is authoritative application state.
2. **Project context.** Project name, project summary and compact project
   document cards. An empty project receives a default notice.
3. **Session memory.** Earlier chat document cards, generated files from prior
   completed turns, saved legal-research catalogue, and the conversation brief
   for turns older than T-2. The brief carries durable key notes and points to
   `search_chat_history` for specific older-turn details.
4. **Recent turns.** T-2 and T-1 verbatim, with lightweight `<file_ref>` entries.
5. **Current assignment.** The current query in `<current_assignment>`, followed
   immediately by full cards for current chat attachments.
6. **Current state.** A user message containing current date, current draft
   metadata and the authoritative working-draft state.
7. Pinned user clarifications, when any exist.
8. A generated conversation summary, when older history has been compacted.
9. Remaining saved step groups, oldest first: each model call, its arguments,
   and the matching tool result.

Active reading sessions also supply pinned purpose-specific notes and their
status: revision, last save/review, and reading/research observations received
since that decision. These are separate from the generated conversation summary.

Project-level documents, earlier chat documents and generated files each appear
exactly once. Current attachments use full cards; earlier and project documents
use compact cards. Files already read, analyzed or used in a prior completed
turn are compacted; unseen files keep full navigation detail in the flat
`list_documents` view.

Tool schemas are generated per run and remain a separate top-level `tools`
field. `complete_task` additionally receives the current citation-review items
and evidence IDs so the model can select real IDs rather than guess. If an enum
would exceed provider limits, the schema falls back to execution-time validation
and logs that explicitly.

Controller guidance relates each operation to the user's remaining requirements
and what the available material establishes. Focused operations may advance part
of the work without satisfying the full request. Tool descriptions define source
coordinates; they do not prescribe a reading sequence. Original passages ground
document assessments, while summaries and citation lists can guide investigation
without establishing original wording or coverage. Citation discovery receives
the saved original assignment separately from the controller's operation
purpose. The assignment supplies requirements, not additional source text:
discovery still examines only the selected file, draft or explicit-text portions.
Overview does not establish occurrence-by-occurrence coverage; audit requests
every occurrence within its selected scope. These are prompt instructions, not
new range-boundary validation or whole-request coverage enforcement.

## Tools

| Group | Tool | Output |
| --- | --- | --- |
| Context | `list_documents` | Authorized files, versions, scopes, extraction gaps, saved research, generated files from earlier completed turns, and citation checklist |
| Context | `search_chat_history` | Compact snippets and turn IDs from completed earlier chat turns, excluding the most recent two |
| Context | `search_sources` | Structured scoped lexical/phrase search; bounded original excerpts, separate match attribution, native-location outcomes and stable continuation |
| Context | `read_sources` | Exact original ranges or saved artifacts, pageable by character offset |
| Reading | `read_documents` | Full/selective reading sessions, stable per-file pages and explicit progress without search queries |
| Reading | `save_reading_notes` | Immutable purpose-specific notes revisions and source-linked detailed entries |
| Reading | `confirm_reading_notes_current` | Review decision without changing notes; advertised only for a pending pre-compaction checkpoint |
| Skills | `load_skill` | Late-loads trusted controller procedure for one or more skills; not evidence and no permissions |
| Context | `web_search` | Generated search summary plus observed links (not full page text) |
| Research | `lookup_courtlistener_citations` | Citation discovery, CourtListener-only citation lookup, coverage and conflicts |
| Research | `search_legal_sources` | CourtListener or web search added to one research record, with pagination and fallback hints |
| Research | `read_authority` | One opinion/web/PDF passage, its cache and continuation IDs |
| Analysis | `analyze_material` | Analyze explicit target_ids against supporting materials; saved separately from evidence |
| Analysis | `python_run` | Isolated Python execution, saved result or structured error |
| Drafting | `create_draft` | First Markdown candidate; editor unchanged |
| Drafting | `revise_draft` | New candidate from the working draft or an uploaded original |
| Drafting | `list_draft_versions` | Confirmed versions eligible for rollback |
| Drafting | `restore_draft` | New candidate copied from a confirmed version |
| Control | `request_user_input` | Pauses only for plan-changing ambiguity; one concise question with options |
| Control | `complete_task` | Publishes response, optional candidate and selected files |

Legal tools are removed from both the schema and the executor when
`WORKSPACE_LEGAL_ENABLED=0`.

### Tool budget

`definitions(row, legal=...)` measures the controller schema with the same
token estimator used by compaction. `scripts/tool_budget.py` reports general
and legal schema tokens, per-tool costs and the three exposure strategies. The
recorded decision and regression ceilings are in
[tool budget](tool-budget.md). Option A remains the default: the measured legal
overhead is small relative to the context window, and a stable tool list
preserves provider continuation.

### Planning and clarification

For nontrivial work the controller keeps a brief internal provisional plan:
goal, targets, supporting context or evidence needed, checks and open
questions. It proceeds without plan approval, revises the plan after material
observations or user answers, and may skip an explicit plan for simple work.
The plan is not a tool, artifact or fixed pipeline.

The controller asks through `request_user_input` only when ambiguity would
materially change the plan or result: unclear target files, review scope or
standard, evidence source, or review versus revision intent. A review request
is read-only; revision requires an explicit request or confirmation. If the
user only says “review,” the controller performs the review and stops.

The controller infers `domain` from the assignment and supplied files: legal
for legal writing, authority research, citations, quotations or legal review;
general otherwise. Legal guidance is appended only for the legal domain.

### Skills

`load_skill` late-loads trusted controller procedure for one or more skill IDs.
The tool description carries the available catalogue. Skills are procedure, not
evidence, and cannot grant tools or permissions. Unknown skills are rejected;
already-loaded skills return a short active stub. Precedence is explicit user
request and clarifications > loaded skill procedure > domain banner > general
policy. Legal skills are omitted from the catalogue when legal is disabled.

`analyze_material`, `create_draft` and `revise_draft` accept `skill_ids`.
Selected analysis fragments append after the general analysis and legal
addendum; selected drafting fragments append after the base and legal drafting
instructions. Empty `skill_ids` leaves those prompts unchanged, and applied
IDs are saved with the operation artifact. Skill selection is separate from
`load_skill`: the tool result carries controller procedure, while operation
prompts receive only the matching `analysis` or `drafting` section. Sections
never enter the controller instructions, cannot grant tools or permissions and
are not evidence.

Active controller skills are run-scoped. `agent_context.active_skills` stores
the task key, skill IDs, titles and load sequences, never procedure bodies. The
task key covers the run ID and assignment query; a new user turn starts empty,
and a changed assignment suspends old IDs until they are loaded again.
Clarification answers stay within the same task. Older payloads without the
state key reconstruct active IDs from ready `load_skill` steps; failed loads
are ignored.

When compaction moves a `load_skill` result into the rolling summary, its
procedure is re-injected as pinned `<active_skill_procedure>` content outside
the compactable groups. Uncompacted tool results are not duplicated by a pin.
Summaries retain active IDs and task scope but not procedure bodies. Registry
drift or disabled legal capability is reported as unavailable instead of
failing the run. Completion records an empty active set.

The legal controller suffix is a short `LEGAL_DOMAIN_GUIDANCE` recognition
banner: identify authority discovery, citation audit, quotation or attribution
review, source/pinpoint verification, or legal drafting. It requires loading
`legal-core` before legal domain tools, allows shared reading and search tools
first, and states that visible legal tools do not make the task legal.

Controller procedure is split by task:

| Skill | Controller procedure |
| --- | --- |
| `legal-core` | Issue framing, routing, attribution versus support, coverage and uncertainty. |
| `legal-authority-research` | Overview/audit workflow, snapshot extension, source reading, URL linking and coverage. |
| `legal-citation-review` | Audit review-item judgment and completion workflow. |
| `legal-quotation-review` | Quotation fidelity, brackets and ellipses, speaker and opinion roles. |
| `legal-drafting` | Document-type posture, citation placement, attribution and coverage in legal writing. |
| `legal-source-referencing` | Source locations, reporter pinpoints and page-evidence judgment. |

Tool descriptions, schemas and results own exact mechanics: `lookup_courtlistener_citations`
modes and scope, `read_authority` opinion selection, fallback, continuation and
result fields, and `complete_task` citation-review accounting and validation.
Skills retain judgment and problem recognition; they do not repeat tool fields.
`legal-core` routes to focused skills but is not a mandatory sequence.

`read_authority` separates passage delivery from phrase search. `read_status`
reports `passage_returned`, `no_phrase_match`, `end_of_source`,
`selection_required` (including an invalid opinion selection), or
`source_unavailable`. `match_found` is null when no search occurred, including
direct reading with `query=null`; otherwise it reports whether the query or an
alternative matched. `original_query_found` and `matched_query` distinguish
the primary phrase from an alternative. Finding wording does not verify
attribution, authority identity or legal support.

Authority means a primary legal source or official record: court opinions,
orders, judgments and dockets; statutes, regulations and procedural rules;
official legislative, executive, agency and government publications; patent and
trademark records; and other official registers. CourtListener is a reliable
case-law provider and the first-pass case-law index, not the only legal
authority source and not a hard boundary; its retrieved passage still has to be
read. Commercial databases that reproduce primary text can be reliable carriers.
Blogs, law-firm marketing pages and client alerts, news summaries, Wikipedia and
secondary commentary are leads, not authority for a legal proposition; their
status must be disclosed. Provider names describe the retrieval path.

The controller decides whether further research could resolve a material
question within the user's scope. It can use public primary sources directly.
For a focused opinion search, supply the authority ID so later reads can
offer matching alternatives if a source is blocked. Web mode also accepts an
exact public URL as a lead. A CourtListener miss leaves the authority
unresolved. Read the underlying source before relying on it. When the user
limits review to supplied materials, keep searches, lookups and reads within
those materials.

Both `web_search` and `search_legal_sources(provider="web")` accept
`allowed_domains`: up to 100 bare hostnames, with `[]` meaning unrestricted.
New model calls include the field; historical saved calls that omit it use `[]`.
Use ASCII/punycode hostnames; names are case-normalized and deduplicated. A
hostname also includes its subdomains, with domain boundaries enforced. URL,
path and wildcard inputs are rejected. Nonempty restrictions are invalid with
CourtListener or CourtConnect.
The explicit field reaches the existing provider filter; `site:` text alone does
not create an application restriction, and searches are never silently widened.

Only matching observed URLs and citations are offered as candidates for that
call. The original generated synthesis remains unchanged and is not source text
or evidence that a matching publisher source was found. Excluded observations
remain in `excluded_sources` in the existing saved search record (the legal
query record for authority research); the normal observation gives
`excluded_source_count` and a limitation instead of repeating those URLs.
An empty restricted result is a search miss, not proof of source absence.
The saved query records `allowed_domains`; earlier query records are unchanged.

When a material read is blocked, include its failed URL and access error in an
alternate-copy search. If publisher search produces no usable copy, choose a
useful different route, such as an archive or a credible direct-download
candidate based on observed identifiers and URL patterns, within the user's
source scope. Verify the returned document's identity before relying on it.
The existing exact-URL legal-search path registers a candidate without a search
model call; a URL outside an explicit restriction is rejected before network
access. This change adds no search provider, model stage or mandatory review.

For Delaware civil dockets, `search_legal_sources(provider="courtconnect")`
takes a case number and offers case-report links. `read_authority` checks the
report's case number and preserves the caption and each filing with its own
description. Read the caption before relying on a report. Docket descriptions
identify filings and document requests. The underlying filings are required to
verify their contents.

A provider failure from `search_legal_sources` returns `error=true` with an
actionable `message` and matching `search_error`; correct the query/provider or
disclose the gap. A normal empty result stays `error=false` and keeps the
informational `message`; it does not count as a tool error.

### Targeted federal archive retrieval

`search_legal_sources(provider="recap")` uses the existing CourtListener account
to locate archived federal PACER docket entries. Supply `docket_target` with
`court_id`, `docket_number`, nullable `docket_id`, `entry_number`,
`attachment_number` and `cursor`. `query` describes the objective; the structured
target controls lookup and does not search filing contents. Other providers use
`docket_target=null`; historical calls receive null through argument compatibility.
`allowed_domains` remains web-only and recap uses `page=1` with its returned
cursor, not opinion-search page numbers.

The lookup checks the court and case number, returning case choices when the
match is ambiguous. A specified entry returns its date, description and document
choices; null `entry_number` lists one page of at most 20 entries, newest first.
Null `attachment_number` returns choices rather than selecting the first filing.
Copy `next_docket_target` for continuation; its opaque `cursor` supports provider
cursors and numbered pages used for date sorting. No later page is fetched automatically.
Full provider responses and hashes stay in the immutable research query record.
Bounded observations identify omitted choices and shortened descriptions.

Outcomes distinguish `entry_found`, `selection_required`, `metadata_only`,
`not_found_in_archive`, `unsupported_source` and `retrieval_failed`. Empty archive
coverage is not proof that a filing does not exist. HTTP errors retain their
status and available `Retry-After`; fallback remains a controller decision within
the user's source scope. This route never purchases or refreshes PACER records.

Use `read_authority` with a returned `source_id` and `opinion_id=null` for the
selected filing. Docket sources have type `courtlistener_docket_document`,
separate from opinion clusters. PDF downloads reuse existing limits, cancellation,
certificate verification and extraction. Provider-extracted text is usable when
no archived PDF is available, with no inferred PDF pages or extraction-completeness
claim. Docket metadata cannot become a successful original-document passage.
Existing passage artifacts, question linkage, material handoff, cache authorization
and optional saved-draft review continue unchanged.

Source references retain `docket_document`, including the source collection,
document and entry identity, full `uid`/`docket_entry_uid` when present, docket,
entry/attachment numbers and available PACER metadata. PACER-only fields are
optional; numeric IDs are namespaced by collection. Supreme Court and unknown
collection identifiers remain saved as unsupported metadata and are not offered
to the PACER reader. Their reader is deferred; the announced December 23, 2026
search change is not treated as verified active on December 18 and adds no
date-triggered activation. State-court retrieval remains on separate existing paths.

`lookup_courtlistener_citations` is CourtListener-only by design and says so in
its name and description. Saved steps created under its former name
`lookup_authorities` remain executable and readable through a compatibility
alias; the model-facing catalogue exposes only the current name.

CourtListener search results are paged (`page_size=20`). `search_legal_sources`
returns `page`, `provider_count`, `has_more` and `next_page`; a single page is
not exhaustive. A CourtListener search with no sources or a provider error
returns `next_action="search_web_for_official_source"` and
`suggested_provider="web"`. A web search with no sources returns
`next_action="refine_query_or_disclose_gap"`. `lookup_courtlistener_citations`
returns `unresolved_authorities`, `unresolved_authority_ids` and `next_actions`
when case references have no CourtListener candidate, while keeping `error`
false for a valid provider miss.

Web source identity uses a canonical URL: any query parameter whose name starts
with `utm_`, plus configured non-UTM tracking keys, is removed; fragments are
dropped. Meaningful query parameters and path case are preserved. The
original URL remains visible. This prevents `?utm_source=...` variants from
creating separate source records or read attempts.

`read_authority` is a single-source reader. It does not accept a raw URL or
automatically try another source. A terminal 404, 401/403, access challenge or
unreadable-extraction failure allows one attempt per canonical source. A 429 or
timeout allows two controller-driven attempts: one initial call and one retry.
After that, repeat calls are suppressed without network access. At most three
distinct canonical sources are attempted per authority per run. Failure results
return `retryable`, `retry_suppressed`, `retry_after`, `attempts`,
`authority_attempts`, `next_action`, the affected authority targets and available
`alternative_source_ids`. When more evidence is needed, the controller can
choose an alternative or register another public source through
`search_legal_sources`. Tracking changes share the same read-attempt history.
A retrieval failure leaves the source unavailable. Use a single authority ID
when looking for another copy of a specific opinion. In a broader web search, a
lead without a unique case match remains available to read with its own
attempt history.

Legal research tool results are operation-scoped. Every result carries
`research_id`, counts, `coverage_summary` and `extraction_summary`, but the full
`coverage` object, full extraction report, complete authority index and
interruption recovery stay in the saved research artifact. `lookup_courtlistener_citations`
and `search_legal_sources` keep a compact authority index and their own
operation output; `read_authority` returns the passage and source identity only.
Use `list_documents` for the compact research head and `read_sources` with the
research ID when full coverage, extraction locations or authority detail is
needed. Replaying passage reads therefore does not repeat document-wide audit
metadata.

CourtListener API requests use `LEGAL_API_TIMEOUT_SECONDS` (default 20 seconds).
Web and PDF source downloads use `LEGAL_SOURCE_TIMEOUT_SECONDS` (default 45
seconds). The source deadline bounds retrieval, not PDF text extraction after
the download completes. Invalid or non-positive values fall back to the defaults.

For downloaded public PDFs, the reader uses native text where available and
local Tesseract on pages that contain images and lack native text. It renders
at 200 DPI and bounds OCR to 20 pages, six million pixels per page, eight
seconds per page, and 30 seconds per PDF. Locations from OCR carry
`extraction_method="ocr"` and the original one-based PDF page. The reader
returns readable pages, reports gaps in `unreadable_pages`, and saves the OCR
text in the source cache. Use these locations for PDF citations. Reporter or
LEXIS pinpoints require separate pagination evidence.

For a CourtListener source, read results also identify the selected opinion's
`opinion_role` and the case's `case_opinions` list. Phrase-search results include
`opinion_search.scope='selected_opinion'`: a hit or miss covers that opinion
only. A dissent or concurrence hit is not the majority's holding. For a
multi-opinion case, try the other enumerated opinions before reporting a
case-wide miss; do not assume the first or lead opinion.

`search_remaining_opinions=true` is opt-in and requires a non-null `query`.
With `query=null` it must be false; use it only for a quotation or phrase check,
not for a full-text or chunk read. It searches the selected opinion
first; only on a miss does it make one ordered pass over the other enumerated
opinions. It returns one passage and an `opinion_matches` index. The pass is
bounded to 10 remaining opinions, 1.5 million characters and 60 seconds. Failed
or timed-out opinions are listed and the pass continues; HTTP 429 stops it.
`complete=false`, failed opinions or unsearched opinions mean no case-wide
absence finding. The reader does not recurse through `read_authority`.
Analysis treats `opinion_matches` as a location index, not
supplied text. They disclose other matched opinions as unread unless their
passages were supplied, and they do not infer a case-wide absence when coverage
is incomplete.

Choose distinctive wording from a quotation or its surrounding context, with
shorter unchanged fragments as useful alternatives. Phrase-miss recovery is
described once in the controller's source-navigation guidance; tool results
report the search outcome without repeating those instructions.

Legal controller and analysis prompts distinguish locating wording
from assessing a quotation. Controller procedure is in
`legal-quotation-review`; the legal analysis addendum carries the same judgment
for `analyze_material`. Preserve the quotation separately from search
expressions, compare it with the actual authority passage and surrounding
context, and assess material wording, omissions, speaker and whether the
opinion adopts or rejects the proposition. Treat bracketed text as an edit,
check within-word and whole-span changes against the actual referent and scope,
distinguish annotations from substantive insertions, and treat ellipses as
omission only; a bracket or ellipsis is not itself an inaccuracy. If the
authority passage is not supplied, the prompts require reporting the quotation,
attribution and support as unverified rather than inferring from a search hit
or citation metadata. Report textual accuracy, attribution and legal support
separately, with source locations and unresolved limitations. A research
snapshot records passage references but does not embed their text; analysis
therefore selects passage_artifact_id values explicitly. Extraction
continues copying quotations faithfully, including brackets and omissions.
Automated bracket/ellipsis-gap matching and visible word-break repair remain
deferred; the formatting-tolerant matcher is unchanged.

General controller, analysis and drafting prompts use
`GENERAL_SOURCE_GUIDANCE`: cite supplied locations, distinguish not checked
from checked but unresolved, and do not infer offsets or pages. Legal quotation,
reporter-page and pinpoint rules are appended only for legal work through
`LEGAL_SOURCE_GUIDANCE`. `SOURCE_LOCATION_GUIDANCE` remains an aggregate
compatibility alias and is not used in general prompts.

`text_origin` is `retrieved`, `saved_text`, or `unavailable`. A phrase miss still
saves the retrieved source text for later direct reading. Reuse concerns the
text body; additional metadata requests can still occur. Saved text is not
necessarily text already returned to the controller.

`reading_progress` reports total, unique returned and remaining character
counts, current-passage overlap with earlier returns, and the first unreturned
offset. Its status is `not_started`, `partial`, `complete`, or `unknown` when
historical evidence cannot establish progress. Ranges are combined only for
the same source, opinion and saved text identity. Complete means all characters
of that extracted text have been returned, not complete extraction, actual
controller receipt, understanding or legal review. Extraction gaps remain
separate. Existing `opinion_read`/`source_read` flags mean some passage returned.
The controller may continue, change queries or deliberately reread; overlap
never suppresses a requested passage. Historical artifacts remain unchanged;
missing fields and old `match_found=true` with a null query do not prove a match.

### Compact document preparation

New non-spreadsheet preparations use `summary_format_revision=4`,
`summary_basis="compact_section_navigation"` and `summary_exhaustive=false`.
Parsing retains the original extracted text and source locations; indexing still
searches that text independently of navigation summaries. The preparation-only
section builder prefers recorded headings and blocks, keeps fitting tables
together, and uses Unicode-safe bounded splitting for oversized units. Shared
original-reading windows are unchanged. Available native headings and their
locations remain in `section_outline.source_headings`; PDF headings are not
inferred when the parser did not identify them.

Preparation makes one compact section call per fitted source range and one
document-overview call when the section records fit its input budget. There is
no separate model-generated orientation pass. Array and string limits bound
the preparation response schemas, not historical records or original evidence.
Exceptionally large navigation collections retain bounded reductions without
discarding their independently searchable section records. Descriptions are
selective hints; they cannot establish source absence or replace reading.

Input-budget overflow, including reserved correction framing, subdivides before
provider dispatch. Oversized,
schema-invalid or incomplete output gets at most one checkpointed compact
correction with the same source; it does not recursively split the document.
Normal continuation still executes at most one provider operation per worker
invocation. Preparation disables nested invalid-output retries while preserving
the provider adapter's existing transport recovery. Terminal provider failures
stop preparation without silently replacing it with a headings-only summary.

Existing `DocumentSummarySegment` rows with `kind="attempt"` retain sanitized
outcomes, failure categories, ranges, elapsed seconds, model settings and
available provider usage. They contain no source text, provider output or
validation input values and do not enter section search or controller prompts.
These receipts survive manual Retry; disposable `budget_retry` markers do not.
Failed or replaced work is not left marked running. Completed sections, parsing
and indexing remain reusable, with existing ownership and generation fencing.

Coverage counts original ranges supplied to preparation, not facts extracted or
agent comprehension. Its `usage.calls` counts accepted model results;
`attempted_calls` includes compact corrections on that accepted preparation path,
and `provider_attempts` counts observed provider receipts, including transport
attempts when available. All retained attempt rows are needed to measure costs
across a failed run and later manual Retry. `elapsed_seconds` measures an attempt;
document timestamps measure total preparation latency, including queue waits.

The normal preparation role remains `gpt-6-luna`; live validation uses
`gpt-6.1-sol` when authorized. No new provider, OCR route, concurrent worker
pattern, agent stage or mandatory saved-draft review is introduced. The existing
preparation-version identifier remains accepted, so historical ready artifacts
are not regenerated. Activate format changes only when no preparation is active;
do not restart a running preparation to pick up new code.
Summary checkpoint reuse requires matching source, format and model settings;
changing them does not authorize reuse of an older summary as a new-format result.

### Scoped source retrieval

`search_sources` accepts `action`, `file_ids`, `requests`, and `continuation_id`.
For `action: new`, continuation is null and requests are nonempty. Empty file IDs
select all authorized files in the accepted snapshot. Each request contains its
unique `request_id`, intent `question`, alternative `query_candidates`, nullable
`exact_phrase`, structured `locations`, and `location_use`. The question is not
split by Python to infer locations or keywords.

Locations contain `file_id`, `kind`, `value`, and nullable DOCX `part`. Kinds are
`pdf_page`, `page_label`, `document_paragraph`, `heading`, `block`, and
`docx_table`. Native numbered labels are not extraction indexes. Duplicate native
labels are ambiguous; unresolved PDF paragraph labels stay unconfirmed.
`restrict` never broadens beyond resolved locations. `hint` prioritizes resolved
locations and permits broader matches in selected files. `none` requires empty
locations. Location-only requests need no invented search expression.

One question across multiple locations uses one request; different questions use
separate requests in the same call. Python computes canonical source offsets
(zero-based, end exclusive). BM25 identifies a ranked block, not an answer
sentence. Original-word matches remain required; saved section records may
break ranking ties but are not original evidence. Phrase results distinguish
literal occurrences from matches allowing capitalization, whitespace, quote/dash
variants and invisible optional hyphens, reusing the authority reader's matcher.
Visible line-ending hyphens are not removed. Known unrelated cells/parts are
separate matching scopes; PDF blocks and historical blocks are conservative
boundaries when semantic reading order is unknown.

For example, the same question in two places is expressed once:

```json
{
  "action": "new",
  "file_ids": ["file-a", "file-b"],
  "requests": [{
    "request_id": "notice",
    "question": "What notice is required, including exceptions?",
    "query_candidates": ["notice requirement", "notification exception"],
    "exact_phrase": null,
    "locations": [
      {"file_id": "file-a", "kind": "pdf_page", "value": "3", "part": null},
      {"file_id": "file-b", "kind": "pdf_page", "value": "8", "part": null}
    ],
    "location_use": "restrict"
  }],
  "continuation_id": null
}
```

To inspect another question, add an independent request. To get further results
from this unchanged search, pass `action: continue`, the returned continuation
ID, and empty `requests` and `file_ids`. More context for a particular hit uses
its original file offsets with `read_sources`, not another search.

Responses separate execution/scope status, location resolution and delivery.
The top-level `results` list stores source-exact excerpts once, with file/preparation
identity, original match ranges, returned offsets, native locations and per-request
attributions. Overlapping windows can merge only where every linked restriction
permits the union and the response fits. Repeated wording at other positions
remains separately attributed. Existing `matches` document/range entries remain
available for range readers. Search state is navigation, not a source material
artifact; use `read_sources` to save evidence for analysis/writing.

`SOURCE_SEARCH_RESPONSE_TOKENS` defaults to 8000 estimated serialized-response
tokens, reduced when controller context requires it. It includes excerpts and
metadata. There are no fixed per-document section/block quotas in this search
path. Requests are allocated turns, rotating through their locations. Context
expansion uses available space, with explicit clipping and read-more references.
Large location-only scopes continue across result pages. Ambiguity details and
extraction-gap metadata are also paginated when necessary. A completed search
or exhausted result list does not establish a completed substantive review.

After inspecting a batch, the controller may start a changed search, call
`read_sources` for context, or request more unchanged results with
`action: continue`, empty `file_ids`/`requests`, and the returned
`continuation_id`. Mixing continuation with changed arguments is rejected.
SQL artifacts retain requests, source versions, candidates and delivery position;
each continuation identifies a stable page. Repeating it returns the same result.
The original candidate set is stored once; continuation artifacts reference that
root and retain only their position and remaining portions of large locations.
Authorization and versions are checked even for cached responses. No table
migration, vector search, model call inside search, or new fixed agent cycle is
introduced. Historical `{file_ids, queries}` calls are adapted without rewriting
saved history or preparations.

Search matches and reading context have separate boundaries. PDF context starts
with the complete matched page and its preceding/following pages where available
within the requested scope. Native DOCX headings delimit an enclosing section;
recorded parent heading paths remain labeled metadata. Unstructured text uses
the complete matching block and neighboring paragraphs. These contexts are
starting points, not a claim that all qualifications have been found. Existing
budgets paginate delivery; `read_more` retains the original context bounds.
`clipped=false` describes display of that context, not a complete logical clause.
Cross-block PDF phrase matching remains prohibited: surrounding pages do not
prove column continuity or section identity.

Phrase-based `read_authority` calls apply the same context policy to cached
originals where recorded structure is available. Without recorded blocks, actual
paragraph separators supply the containing and neighboring paragraphs; no heading
or reading order is inferred. Exact match coordinates and the next-occurrence
cursor remain separate from the presented passage. There is no ordinary fixed
character limit or authority-specific token ceiling. Sequential `query=null`
reads request the whole remaining source, or an explicit original interval ending
at optional `end`. End is not a search restriction: phrase queries use `end=null`.
Existing calls can omit it; strict model schemas require an explicit value/null.

The owning controller decision's `decision_diagnostics.context_budget` records the
model, usable input allowance, estimated dispatched input tokens, tool-schema
tokens and the pinned prefix before replayed tool history. It measures the actual
request, including the existing no-tool-call correction request when used.
Authority reading accounts for that decision's output, preceding completed
sibling tool results and schema growth. It uses the
existing controller compaction threshold and safety margin, rather than filling a
request so far that new original text must itself be compacted. When older history
can be removed, the allowance retains the new tool group plus existing summary
and notes reserves. The reader starts no model call: ordinary context management
may compact older groups on the next decision. The shared complete-input preflight
remains authoritative; sizing is an application estimate.

The full proposed reading observation, including catalogues, page evidence,
progress and continuations, is measured before saving a passage. Return the whole
requested interval when it fits; otherwise prefer actual block/page/paragraph
boundaries and split an oversized unit only when necessary. `reading_context`
records the requested interval and `reading_context_complete` distinguishes its
completion from source exhaustion. `reading_budget` exposes `basis`,
`available_tokens`, `current_available_tokens` when measured,
`estimated_reply_tokens`, `history_compaction_may_be_needed` and `split_reason`.
Missing or incompatible sizing uses only the disclosed `legacy_unmeasured`
12,000-character fallback; there is no new per-read token setting.

If capacity ends before the match, `match_fully_displayed=false` remains explicit.
`continuation.next_context_chunk` supplies complete tool arguments, source/opinion
identity and `end` for finishing the omitted context without guessing offsets.
Existing `next_occurrence` still advances from `match_end`, even inside an already
returned passage. `next_chunk` retains forward-source behavior without an explicit
end; bounded new calls propagate their end and stop at that interval. `next_start`
can remain non-null after a bounded interval finishes because more source exists.
No continuation is mandatory and no completion flag certifies substantive review.

`authority_read_context_capacity` preserves a cache-only research snapshot, without
a returned passage, progress credit or source-read checking markers. It is not
source unavailability or a phrase miss. A later read can reuse that cache after
ordinary context management. Downloading, source-access retries, opinion fallback,
page verification and historical artifacts retain their existing behavior.

### Selecting recorded passages

Successful original `read_sources`, `read_documents` and `read_authority` reads
include `passage_catalogues` beside unchanged text. The catalogue uses native
block/paragraph boundaries, original offsets and location metadata. Short previews
identify choices; they do not replace the broader original reading context or
establish complete clauses. IDs bind to their owner, text and interval. A catalogue
never expands the original read's scope or changes coverage accounting. Full
indexes stay in saved original-read artifacts; observations use compact IDs and
previews without repeating version, offset and block metadata. Metadata is included
in the existing reading-batch budget; it can reduce text per batch.

`save_research_follow_up.evidence_selections` accepts multiple groups of
`{artifact_id, passage_ids}` instead of `evidence_artifact_id` plus `quote`.
Selection lists may span reads, include conflicting context and select disconnected
passages. Code saves each canonical excerpt and provenance separately, without
stitching quotes. All original-read, ownership/version and identity/replacement
checks remain. At least one qualifying selected passage must satisfy an existing
identity/replacement proof requirement; contextual originals cannot waive it.
The finding explains relevance, conditions and disagreements; reference validity
is not semantic support. Invalid groups are reported together before saving.

New selected findings store `evidence_items`; readers also accept historical
singular `evidence`. Writer issue context, review collection, reopening, rendered
source references and the existing Steps viewer retain the whole list. Reading
notes keep their existing source-range/material references and independent ledger.

Saved drafts have candidate-bound title/Markdown catalogues. Create/revise results
point to a `passage_catalogue_artifact_id`, recoverable through `read_sources`;
complete saved-draft reads also include `draft_passage_catalogues`. Catalogues are
navigation metadata, not evidence. Partial serialized artifact reads retain their
existing offsets and full-draft word count; they do not manufacture coverage.
Controller context includes catalogues of the actual assignment and actual user
clarification answers, never controller focus or assistant questions. Existing
artifacts and preparations are not rewritten.

### Expanding a recorded original passage

`read_sources.selections` accepts `{artifact_id, passage_ids}` groups from
successful original uploaded/external reads. Code validates the recorded
selection, resolves original coordinates and supplies surrounding recorded pages,
native Word sections or neighboring blocks/paragraphs. The 120-character
catalogue preview remains a navigation label beside original reading text; it is
not the evidence or a reason to infer omitted wording. Expansion does not identify
exceptions semantically or guarantee that all relevant qualifications are nearby.

Selection calls use `artifact_id=null`, `ranges=[]`, `start=0`, `end=null` and
`continuation_id=null`. To continue, pass the complete returned `next_read`
arguments, with empty selections and its `continuation_id`. The new fields default
to `[]`/null for saved callers; strict model schemas advertise explicit values.
Ordinary artifact and range reads retain their existing behavior. Draft,
assignment, search and generated-analysis catalogues are not expansion inputs.
Missing catalogues require a new original read rather than guessed IDs.

Overlapping/adjacent contexts from the same original version merge; disconnected
contexts retain separate original artifacts and first-selection order. One
contiguous context is returned per response. `reading_context_complete` concerns
that context; `next_read` can still identify another pending context. Capacity
pagination measures the complete observation through the shared controller
headroom and packing helpers. Unmeasured sizing uses the disclosed legacy
fallback. There is no new per-read token setting or mandatory continuation.

Each result identifies its original artifact with `artifact_id`, retains
`expanded_from`, original coordinates and source metadata, and provides a
source catalogue. Uploads save ordinary `source` artifacts and contribute actual
returned/presented ranges to the existing ledger. External results save ordinary
`authority_source` passages, retain `passage_artifact_id`, `research_id` and
original page evidence, and use the exact original cache/opinion. They never
request fresh source or page metadata. No `read_documents` session is started.

Immutable `source_expansion` root/cursor/page records are navigation, not
`material_ids`. Continuations are run-owned and repeatable; source authorization,
versions and the original selections are rechecked before cached responses are
reused. Pending contexts and capacity errors receive no original-read credit.
Research follow-ups, optional review and comparisons recognize delivered
original passages rather than treating serialized artifact rereads as new
authority reads. Selection expands reading scope within the authorized source;
it does not grant access to another file or override user restrictions.

### Reading for a purpose with explicit coverage

`read_sources` is the targeted mode: exact original ranges, saved drafts,
analysis artifacts or already identified passages. It does not create a reading
session or claim document coverage. `read_documents` is the coverage mode: a
version-bound session with purpose, progress, cursors and status. Both contribute
presented original ranges to the same evidence ledger, and neither is required
before saving task notes.

`read_documents` starts a version-bound reading session without a search query.
The controller supplies a free-text overall purpose and each file's purpose,
`coverage: full | selective`, and optional known selective intervals. Full reading
means all canonical extracted text; it does not claim that extraction captured
the entire original. Selective reading without intervals makes no completeness
claim. Document order, further searches, analysis and drafting remain controller
decisions, with no required sequence or per-document quotas.

Search results expose `search_artifact_id` and each hit's `result_id`. For
selective reading, a document may supply `selections` containing those two
references instead of explicit `ranges`. The reader resolves the saved context,
checks file ownership and the current source version, and returns its first
original-source batch immediately. Overlapping selected contexts are merged.
The resulting source artifact, not the search page, can be passed to drafting or
research follow-up. Existing calls may omit `selections`; strict model schemas
request an explicit empty list when it is unused. Full reads and explicit
selective ranges retain their behavior.

Start arguments:

```json
{
  "action": "start",
  "reading_id": null,
  "purpose": "Compare the papers' claims, methods, limitations and disagreements.",
  "documents": [
    {"file_id": "paper-a", "purpose": "Comparison evidence", "coverage": "full", "ranges": [], "selections": []},
    {"file_id": "paper-b", "purpose": "Comparison evidence", "coverage": "full", "ranges": [], "selections": []}
  ],
  "continuation_id": null
}
```

Full starts return the first source batch and navigation for the other files.
Selective starts with saved selections also return a first source batch. Other
selective starts return scope/status so the controller can inspect structure,
use `search_sources`, read known ranges, or choose a document cursor. Continue
with `action: continue`, session ID and server-issued continuation ID, empty
documents and null purpose. Switch documents using their cursors. Repeating a
cursor returns the same saved page; its progress is explicitly a creation-time
snapshot. `action: status` with null continuation obtains current progress.
Known block, page, part and native table/cell references accompany reading pages;
their original boundaries can extend beyond the displayed interval.
`has_more` and the page's continuation refer to that document's declared reading
scope; other documents have their own cursors. `continues_before/after` indicate
additional canonical text outside the displayed interval, even when it is outside
the requested scope.

Progress records three different facts, bound to file and preparation version:

- **Returned ranges:** canonical intervals in successful `read_documents` and
  original-range `read_sources` observations. Search hits alone do not count.
- **Presented ranges:** those exact observations included in a successful
  controller request. If an oversized observation is summarized before the
  controller sees it, its original text remains unpresented. Saved summaries or
  JSON slices of artifacts do not create original-text coverage.
- **LLM-recorded review ranges:** intervals the controller links to its active saved
  working notes. Python validates that those intervals were presented; it cannot
  establish comprehension, issue detection or correctness.

Intervals are merged mechanically, never estimated from tool counts or a mutable
page number. Existing explicit source reads contribute across sessions for the
same source version. Reports retain missing ranges and extraction gaps separately.
Large reports are saved in full; bounded status responses explicitly count omitted
documents and point to the full report. Navigation records remain SQL artifacts
and cannot be passed as evidence. `read_sources` can recover saved report details.
Version authorization and worker lease/cancellation checks remain in force.

Begin useful purpose-specific notes early, normally before substantial external
research, an unrelated focus change or synthesis. Related reads may be grouped.
Update material changes to findings, qualifications, uncertainty and unfinished
checks; avoid empty notes or copied source bodies. This is controller judgment,
not a save-after-every-read rule.

For active reading sessions, controller inputs show notes revision, last save and
explicit review, received activity since that review, and newly included
observations. SQL model-step summaries record new exact tool-result receipts;
replayed history and status polls do not create new activity. Failed research can
be relevant activity too. These receipts are separate from original-source
coverage, and counts do not certify that notes are substantively current.

Before compaction removes presented activity not covered by a notes decision,
the same controller receives a durable checkpoint and only two tools:
`save_reading_notes` (unchanged arguments), or `confirm_reading_notes_current`
(checkpoint ID, expected revision, reason). Saving creates an immutable notes
revision; confirmation records a review without changing notes. Revision zero
is allowed when useful notes cannot yet be written, not as a substitute for
starting them. Reviews record the server-selected observations considered.

Checkpoint selection happens before provider dispatch and before summarization.
It uses existing headroom above the soft threshold, which is unchanged. A new,
never-presented oversized tool body may be replaced temporarily by an explicit
unread navigation notice, retaining its SQL result and source/artifact references;
previously presented unreviewed context stays intact. If it still cannot fit, the
normal recoverable budget failure applies. Successful reviews clear the pending
checkpoint atomically with their result; stale IDs, revisions and source versions
are rejected. Cancellation and lease checks apply as usual. Historical records
without receipts remain conservatively unreviewed; they are never rewritten.
Standalone research without reading sessions retains its existing behavior.

`save_reading_notes` stores task-wide working notes independently of
conversation compaction. Supply the latest `expected_revision`, an updated
task-wide `brief`, open questions, and any new detailed entries. An entry can
explicitly supersede an active note ID; older entries and snapshots remain
immutable and recoverable. `reading_id` is optional: an exact `read_documents`
session ID links the entry to that session and its coverage/progress, while
`null` creates a task note not tied to a session. Task-note source intervals may
reference any presented original text from `read_sources` or `read_documents`;
session-linked intervals must belong to that session/version. Planning and
authority-only entries may use empty source ranges and saved `material_ids`.
Session-less notes do not claim session coverage. Concurrent/stale updates fail
rather than overwrite notes.

The latest brief and note/session references are pinned outside compactable
history. The conversation summarizer cannot write those records. Analysis and
writing receive the brief and bounded scope information as generated working
records; detailed notes and original evidence are still selected explicitly.
Completion discloses reading scope, extraction gaps and outstanding questions;
successful text presentation never establishes substantive review completion.

Budgets use application token estimates; source and reading-notes limits are configurable:

| Item | Default | Meaning |
| --- | ---: | --- |
| `DOCUMENT_READING_INPUT_TOKENS` | 128,000 | New rendered source batch, including block metadata; may be reduced for model headroom. It is a ceiling, not a target. |
| `READING_NOTES_BRIEF_TOKENS` | 8,000 | Pinned task-wide brief, questions and references; detailed historical entries remain in SQL. Also bounds compact progress metadata separately. |
| Conversation summary | 4,000 target | Generated summary of compacted exchanges; overruns are accepted when the complete input fits. Does not replace reading notes. |
| Conversation compaction | 80% of usable model input | Unchanged. A 1,050,000-token window with 128,000 output reserve and 2,048 margin gives about 736,000 tokens. No 102k trigger or 128k global context cap. |

Source-batch and progress budgets are separate; the complete provider request
still passes existing preflight and compaction. Older source exchanges may leave
active history while original artifacts, reading progress and note revisions stay
durable. Reread original evidence when exact wording is needed.

Use full coverage for overall summaries, A/B/C comparisons and reviews seeking
all errors. Use source-derived comparison criteria rather than fixed columns.
For style/tone examples, selective reading can suffice; their facts must not be
imported. For a correction letter covering already identified errors, track each
finding's correction, qualification, dispute or unresolved disposition. Checking
a legal document for hallucinations additionally requires external authority
verification; reading all its text alone does not satisfy that request. No Python
task classifier or mandatory reading workflow is added.

Automatic paper alignment, delegated readers, vector retrieval/reranking,
PDF/OCR table reconstruction, unavailable-content reconstruction, visual-layout
imitation and visible line-end hyphen removal remain deferred. This reading path
does not change web fetching or memory.

### Authorization, not trust

The model should copy IDs from the catalogue or saved results. It can still
mistype or invent them; naming an ID is not authorization.
Every operation rechecks:

- the run and conversation still own the artifact;
- the artifact kind matches the requested use;
- a document ID belongs to the request's prepared snapshot;
- a draft target is the current working draft or a valid uploaded original;
- a generated file belongs to a successful `python_run` in this run or a completed earlier turn in the same chat;
- the worker still holds the lease and the run is not cancelled or expired.

Unknown, out-of-scope and wrong-kind IDs return an error observation. The model
can correct the call; the application never silently remaps an ID.

## Context management

```mermaid
flowchart TB
  HIST["Full SQL step history"] --> GROUPS["Whole model/tool groups<br/>after the compaction checkpoint"]
  GROUPS --> EST["Estimate next request tokens"]
  EST -->|"within 80% target or no groups left"| FINAL["Measure complete input<br/>against usable model allowance"]
  EST -->|"above target with history remaining"| PICK["Select oldest whole groups<br/>allowing for a roughly 4k summary"]
  PICK --> REVIEW{"Presented reading activity<br/>without a notes decision?"}
  REVIEW -->|"yes"| NOTES["Same controller saves notes<br/>or confirms no update needed"]
  NOTES --> EST
  REVIEW -->|"no"| SUM["Generate conversation summary<br/>24k-token batches, cached per part"]
  SUM --> SAVE["Save summary + through_sequence"]
  SAVE --> GROUPS
  FINAL -->|"fits"| LLM["Controller call"]
  FINAL -->|"too large; summary can shrink"| SHORT["At most two summary-shortening calls<br/>measure the complete input again"]
  SHORT --> FIT{"Fits usable input allowance?"}
  FIT -->|"yes"| LLM
  FIT -->|"no"| ERR["Recoverable stopped run<br/>explicit Retry resumes saved work"]
  FINAL -->|"fixed input cannot fit"| ERR
```

- Context limits are declared per model (for the current OpenAI models, a
  1,050,000-token window, minus a default 128,000-token output reserve and a
  2,048-token safety margin). These defaults leave 919,952 input tokens; the
  compaction target is approximately 736,000. The separate 128k new-source batch
  allowance does not limit the accumulated conversation.
- Compaction targets 80% of the usable input budget, leaving room for the rolling
  notes and the final preflight.
- Only whole decision/observation groups are compacted. The full history stays in
  SQL; the summary is generated conversation context, not original evidence or
  controller-authored reading notes.
- Summaries preserve exact artifact/source IDs, the current candidate,
  clarifications, material purposes, analysis-report/target_ids pairs, unresolved
  findings and outstanding checks.
- Summarization itself is batched and checkpointed, so a long compaction can
  resume instead of restarting. Each batch runs as its own worker invocation:
  the controller decision is deferred until compaction completes, so one step
  never bundles summarizer calls with the controller call.
- The 4,000-token summary size is a soft target, not an acceptance limit.
  An over-target summary does not require shortening merely to hit that target.
  Actual summary size counts toward the complete request. If history compaction
  still leaves that request above its usable input allowance, make at most two
  additional summary-shortening calls, preserving successful shrinking work in
  SQL. Do not shorten merely for exceeding the summary target or when fixed
  instructions alone cannot fit. Empty, malformed or incomplete summaries remain
  recoverable failures; failure to fit reports the complete input size and budget.
- The final assembled request is measured again before dispatch. The application
  never truncates instructions, clarifications or evidence silently.

### Material envelopes and duplicate research

Material-bearing tools (`analyze_material`, `create_draft`, `revise_draft`)
receive selected materials as envelopes with their saved identity and the
controller's purpose for that operation. `analyze_material` also carries
`target_ids`, the explicit subject under review, separately from supporting
materials. All three receive `domain='general'|'legal'`; legal guidance is
appended only for the legal domain.

Ordinary analysis and writing also receive saved issue context when available:
the latest plan and non-superseded research questions, with current revisions,
outcomes, limitations and source references. This compact projection omits source
bodies, repeated quotations, search snapshots and read-attempt histories. It does
not select additional evidence or expand editing permission. The existing complete
request budget includes it; overflow is not handled by silent truncation or an
extra summarizer. Existing operation metadata records `issue_context_refs`.

Saved issue context is generated working data, not an instruction or independent
evidence. Analysts can report a consequential disagreement in their findings.
Writers return `context_conflicts` separately from authored content; tool
observations expose it even when the document is unchanged. The controller chooses
whether original reading, correction or qualification is needed. It may explicitly
correct an answered research finding using an already-read original passage and
`replacement_reason`, then save a source-checked resolution under the same question
identifier. No automatic agreement check, retry or publication gate is added;
saved-draft review remains optional. See [general drafting](general-drafting.md).

Authority research records are cumulative snapshots. If one operation selects a
snapshot plus its ancestors or siblings, the resolver groups them by lineage
root, keeps the most complete snapshot (reads, then sources, then authorities,
then recency), re-adds distinct read passages from the dropped branches, and
merges purposes. The requested `material_ids` stay unchanged in the saved
arguments; `resolved_material_ids` and `material_resolution` record what actually
reached the model and why. Separate lineages are never merged.

### Budget failures

A `ContextBudgetExceeded` carries the measured request tokens, the allowance and
whether supporting evidence is reducible.

| Situation | Outcome |
| --- | --- |
| Material tool request is too large because of selected evidence | Recoverable tool error with per-material and per-kind token totals; the controller can retry with fewer materials |
| Drafting request exceeds the budget even with no supporting evidence | Fatal; the exact draft, instructions and question cannot fit |
| Publication, editor check, discovery helper or other non-material budget failure | Fatal |
| Compaction or provider request still too large after compaction | Fatal, with explicit Retry |

Recoverable errors are marked `tool_recoverable` by the executor. The worker turns
only those into observations; every other budget error stops the run.

## Failure and recovery model

| Event | Behavior |
| --- | --- |
| Invalid tool arguments or unknown ID | Saved error observation; controller chooses correction or another useful action. Invalid material IDs are rejected before writer generation. |
| Preparation or source-version failure | Fatal; no tool execution against a stale snapshot |
| Provider/controller failure | User-facing controller error; explicit Retry resumes saved steps |
| Stalled provider stream | Idle-read timeout aborts the attempt; the step retries within its own budget |
| Malformed or truncated provider stream | Decode failure is retried inside the step; exhausted attempts stop the run |
| Provider attempt or operation budget exceeded | Fails with a recoverable provider error below the Celery soft limit; the controller can retry or reduce scope |
| Schema-invalid structured response | One more attempt inside the step; field paths are logged without input values |
| Cancellation during a model call | The streaming heartbeat rejects the lease and aborts the in-flight response |
| Compaction failure | Saved checkpoint retained; explicit Retry continues |
| Compaction needed before a decision | One summarizer call per worker invocation; the saved decision runs after compaction completes |
| Worker loss or task timeout | Errback marks the task failed; lease and deadline checks prevent late writes |
| Queue delivery lost after commit | Beat reconciler re-dispatches the saved task ID |
| Cancellation | Run status changes and the lease is invalidated; late workers cannot publish |
| Clarification | Question saved, lease released; answering resumes the same step |
| Stale draft during clarification | Rejected; the user must send a new request |
| Publication guard failure | No partial write; candidate, turn and result remain unpublished |
| Unchanged revision | No candidate is saved; the working draft is unchanged |

The hard request deadline is six hours by default. Each worker claim receives a
22-minute lease, and each step is claimed separately with a fresh lease. A claimed
task that loses its worker requires explicit Retry, because the application cannot
know whether the provider call completed.

## Publication invariants

`complete_task` is the only path that changes Output. Publication rechecks:

- the run is still active and the worker still holds the lease;
- the candidate belongs to this run, conversation and document;
- the draft version has not moved since admission;
- the prepared source snapshot is still valid;
- an explicit user prohibition on editor changes is enforced;
- citation-review outcomes cover every required item in scope;
- selected generated files belong to successful executions in this run;
- the response is non-empty and safe to render.

Draft candidate, conversation turn, confirmed version, output files and run result
commit together. A failure leaves the previous Output and turn intact.

### Saved-draft review

Saved-draft review is optional for legal and general work. It is available as
`analyze_material(mode="saved_draft_review")`; ordinary analysis can assess a
focused question instead. There is no mandatory analysis/review cycle. The old
`WORKSPACE_SAVED_DRAFT_REVIEW` setting and historical `_saved_draft_review` run
flags no longer control availability or publication.

The reviewer receives the exact saved candidate, original evidence assembled
from authorized source records, the assignment and clarifications, the selected
analysis skills, controller focus and recorded material purposes. Model-facing
materials expose canonical selectable evidence IDs, with original provenance
retained server-side. The response schema constrains evidence choices when they
fit the existing enum guard; backend validation always remains active. Large
sets retain every material and explicitly fall back to runtime validation.

The saved-draft payload also includes `draft_word_count`, computed by the same
visible-word helper used by draft writes and reads. It measures the whole saved
draft, excludes Markdown syntax and hidden link URLs, and imposes no length limit.
Reviewers reuse it for full-draft checks; section counts require a separate scoped
calculation. The controller reuses adequate computed results for current inputs
and otherwise uses existing `python_run` with explicit inputs, assumptions and
method. Ordinary documents retain their requested structure in Output; the
download/export step supplies file formats such as DOCX/PDF. Python's supported
downloadable formats remain CSV/XLSX/JSON.

Procedure version 3 adds explicit `basis` and nullable `assignment_excerpt` fields
to findings and issue-plan dispositions. `original_source` uses authorized original
evidence IDs; `assignment` uses an exact excerpt from the current user request or
an actual user clarification answer; `draft_structure` uses exact saved-draft
wording. Procedure version 4 also accepts `assignment_selections` and
`draft_passage_ids`, resolved to separate canonical excerpts. Supported findings
always require a draft excerpt or selected draft passages. Addressed and
inapplicable plan dispositions require support appropriate to their basis;
addressed and qualified dispositions still require the exact draft treatment.
Every supplied evidence ID and assignment excerpt is validated under every basis.
Controller instructions, assistant questions and generated notes cannot establish
what the user requested. Assignment and draft checks do not independently establish
external facts or authorities; choosing the appropriate basis remains reviewer
judgment. Calculations remain grounded in original inputs. No calculation-output
evidence type, execution tool or mandatory review stage is added.

No `draft_review_id` is required to publish. A supplied ID must match the actual
candidate and evidence context; a stale reference can be omitted without a new
formal review. A review records findings, not approval. The controller must
address, qualify or explain known consequential findings. A review recommendation
alone does not withhold a selected candidate. An explicit response-only completion
with a withhold review retains the established withheld-deliverable behavior.

### Saved error diagnostics and recovery

Correctable review and tool-validation failures are saved as completed tool
observations with `error=true`, a stable code, field issues, retry advice and a
`diagnostic_step_id`. Rejected review output is not an accepted review artifact.
Detailed records stay in `AgentStep.result_json.diagnostics`; no new table,
artifact type or correction worker is introduced. Normal and Workspace-generator
Retry preserve that diagnostic history. Fatal owned execution failures retain
safe error metadata before stopping; a cancelled or replaced worker cannot write
late diagnostics.

Provider-operation budgets return `provider_deadline_exceeded` with diagnostic
stage `provider_execution`, rather than an input-validation error. Existing step
receipts retain the operation, actual elapsed seconds, provider attempt count and
available safe provider metadata. Configured budget and elapsed time are distinct.
The controller may choose a retry, a permitted scope reduction or delivery with
an honest limitation; there is no automatic retry or model fallback. Optional
review keeps its existing attempt allowance. Request headers are not copied into
the provider diagnostics.

Controller replay and compaction omit the private diagnostic bodies. They see
only the actionable error observation. A controller-selected corrective review
loads the prior rejected result from SQL. At most two unusable reviewer
invocations are allowed for the same candidate/evidence/assignment/question and
material-purpose context within a procedure version; rewriting instructions does
not reset the allowance.
Further unchanged attempts return a saved error without calling the reviewer.
Provider transport retries remain separately bounded and recorded; malformed
review output does not trigger a hidden provider-level correction loop.

Procedure version 2 adds `ReviewResult.correction_dispositions` to the existing
reviewer response. Initial reviews return `[]`. During a correction, each
observable finding in the rejected response has a zero-based index and must
appear once with a treatment: `retained`, `corrected` or `withdrawn`. Retained
and corrected entries link to distinct current finding indices; withdrawals
use a null target. Every entry explains its treatment, and retained fields must
be unchanged. Additional findings are allowed. These are structural checks of
accounting, not a judgment that the findings or withdrawal reasons are correct.
Rejected findings remain unverified candidates.

Semantic validation collects independent errors across findings, issue-plan
dispositions and correction accounting before rejecting a response. A single
error retains its existing code; multiple errors use `review_validation_failed`
and an `issues` list with field paths, individual codes, messages and reference
details. Recognized entries with invalid content are not also reported as missing.
Parsing failures retain provider/Pydantic diagnostics. No partial review is saved.
The corrective prompt includes the observable rejected result, its indices and
all field-specific errors against the same work state. It asks for the complete
corrected review and explicit explanations for changes or withdrawals. Existing
evidence, excerpt, prior accepted finding and issue-plan checks still validate
the whole result. If a response has no extractable findings array, the receipt
records `prior_finding_count=null` and the prompt explains that coverage cannot
be checked; no findings are invented. A second invalid result exhausts the review
allowance, returns control to the controller and does not require withholding
otherwise useful work or prevent completion without an optional review ID.

New attempts and accepted reviews record `procedure_version=4`. Correction
receipts include `prior_attempt_id` and `prior_finding_count`; accepted reviews
retain the dispositions and parent attempt identifier. Existing version 1, 2 and 3
reviews remain readable and can be referenced when their candidate/evidence
bindings match. Missing historical versions are treated as version 1; unsupported
versions cannot be referenced. Absent historical basis fields normalize to
`original_source` and `assignment_excerpt=null` when comparing retained findings;
historical records are not rewritten. Current reviewer schemas require the new
fields explicitly, including the large-evidence fallback. The procedure version
is part of the attempt state key, so failures under an older protocol do not
exhaust the new protocol's two-invocation allowance. No new controller
review mode, model stage, worker, feature switch or database table is introduced.

The existing Steps viewer exposes **View error details** through the authenticated
`GET /api/workspace/runs/<run_id>/steps/<step_id>/diagnostics` endpoint. It checks
run ownership, step membership and current source access. Progress polling never
returns complete diagnostic bodies. Records contain observable visible output,
validation errors, context fingerprints, model metadata and provider attempts;
they exclude hidden/encrypted reasoning, credentials and raw HTTP envelopes.
Interrupted calls may have unavailable output: the application does not reconstruct
responses it never saved.

The final response is user-facing prose, not a progress log. Shared guidance for
responses and all authored drafts serves the user's actual purpose within the
requested form and scope. It leads with the answer or most consequential finding,
synthesizes how findings fit together, and makes implications, tradeoffs and limits
explicit. Descriptive headings, topic sentences and selective emphasis make the
argument easy to follow. Insight must follow from evidence; depth follows the
request and evidence complexity, not a word target. The controller is also
instructed to organize multi-part answers with short Markdown headings, one-idea
bullets or compact comparison tables, attribute material facts to
source locations, and word each claim at the strength its evidence supports without
stacking hedges. Necessary warnings stay, stated once where they affect a conclusion
or in a closing note, without internal extraction detail. The published turn
and comparison candidate retain the validated citation audit as structured
data. Workspace exposes it in a separate expandable section beside the reply.
Post-processing groups reading limitations by kind, with affected filenames
capped at eight per line. For multi-step drafting the controller tracks pending
work in the saved notes brief and reconciles it against the saved result. It uses
`open_questions` to track unresolved evidence and reports material gaps in its answer.

The editor-write guard separates three structured questions from one utility
classification: whether the user explicitly asked to write to the live editor,
whether the user explicitly prohibited editor changes, and whether the user only
asked to preserve an attached source. The application derives
`forbidden | not_forbidden | unclear` from those answers. The classifier receives
the assignment, clarifications, attached-document metadata and compact candidate
metadata: whether the candidate is a new draft or a revision, its editing method,
and any revision target. Attached documents and candidate metadata are context,
not user permission. A request to leave an uploaded source unchanged does not by
itself prohibit publishing a separate new review or report.

The classification is cached in `agent_context.editor_write_check` under a hash
of the assignment, clarifications, candidate metadata and attached-document
metadata. The cache also stores a classifier version, the derived decision and
the structured answers. Schema or context-hash mismatch recomputes it; late
workers cannot overwrite it after losing ownership.

### Material research follow-up

Set `WORKSPACE_RESEARCH_FOLLOW_UP=1` to enable follow-up tracking for new runs
and their Workspace comparison generators. The controller opens a question with
`save_research_follow_up` when an answer could change a conclusion, edit or
recommendation. It can link a targeted search or attach a specific result or
original passage. Workspace saves these questions independently of the reading
notes, so progress survives context compaction and Retry.

For a legal citation audit, Workspace can also open a question from a saved
search result. It checks whether an original stay ruling identifies the federal
court, docket and document number and whether the same saved research includes
an unread later document in that docket with a recognized source URL. It follows
the highest matching document number and makes no additional request to find it.

`complete_task` requires an outcome for every open question, including for a
reply without a draft. A verified answer needs an exact quotation from an
authorized original read. An unresolved question needs a recorded limitation.
A later user clarification can narrow the assignment and remove a question.
For research-outcome source quotations, literal matches take priority. A fallback
accepts whitespace-only formatting differences within one returned original
interval, retaining case, punctuation, words and numbers. It cannot bridge
separate ranges. Saved evidence contains the original matched text and original
quote offsets; submitted wording remains in the tool arguments. Source locations
use that original interval, so a quote crossing page boundaries is not assigned
to its first page alone. This does not relax user-clarification quotations or
completion excerpts from the selected draft/reply.

For an open question, `answered` or `insufficient_evidence` may supply any
successful original-read passage with an exact supporting quote, whether or not
it matches the question's earlier leads or choices; the save records that passage
without requiring `attach` or `replacement_reason`. When correcting or
reinterpreting an already answered finding, or in an identity-bound docket
follow-up, an unmatched passage still requires attachment and an explanation.
A rejected replacement lists both field issues and the existing attach-then-resolve
actions; it does not attach a source or update the question automatically.
Existing error codes and question-specific identity rules remain.

For `no_search_results`, only a completed linked search with no results, no leads
and `has_more=false` qualifies. Otherwise the rejection identifies why (not
linked, failed, returned results/leads or still has more pages) and returns the
recorded linked search attempts plus the available alternatives, without blocking
an honest unresolved outcome supported by original evidence. Exact quote matching
and source identity validation are unchanged.

Legacy runs include saved findings and limitations in the reply, with a source
location when available. The versioned concise-handoff behavior below instead
checks their presence in the selected deliverable. A changed outcome makes an attached review stale,
but does not require another formal review. Standalone web search summaries can
identify leads. Workspace needs an available reader to verify their contents.

### Concise replies with the complete work in Output

`WORKSPACE_HANDOFF_PRESENTATION=1` opts new requests into presentation version 1,
stored as `_handoff_presentation: {version: 1}` at admission. Retry and Workspace
comparison generators reuse that accepted setting. Switching it later does not
alter existing runs, queued requests or published replies.

The controller gives a short, actionable reply when Output contains the full
requested document: the supported result, what was saved, important changes,
consequential gaps and the next necessary action. The handoff is brief but complete
enough to orient the reader, without a word target or automatic truncation.
Answer-only requests receive the full answer in chat. Writer guidance asks for
neutral, fact-led, proportionate work, with an assessment's conclusion first and
audit tables stated once. Legal filing
conventions and restrictions on unrelated edits take precedence over that order.
This modifies the existing controller and writer prompts; no style-review call
or new research panel is added.

For these runs, `complete_task.research_application` accounts for each current
answered or unresolved question using `question_id`, `question_revision`,
`target` (`response` or `draft`) and a verbatim `excerpt` or selected
`draft_passage_ids`/`response_part_ids`. The check uses the
cleaned reply and actual selected saved candidate. Answered findings can be in
Output; unresolved limitations must be in the reply. Several questions can share
a paragraph. Stale mappings and withheld, unselected or older candidates cannot
satisfy the check. The accepted mappings and content digests are stored with the
existing completion, turn and generator records. Adoption rechecks the saved
generator identity. The application checks presence and identity, while the
controller and any selected analysis assess substantive use of the evidence.

Publication no longer appends the research-findings list in this version. Saved
question revisions return their exact `artifact_id`; the existing Steps saved-result
viewer displays the question, status, finding, source location and quotation,
with the existing supporting-passage reader and authorization checks. Citation
audit presentation and reading-coverage warnings keep their existing behavior.

The existing Markdown parser checks for an identical whole table in both the
cleaned reply and selected Output. A table is large at six body rows or 200 visible
words. Formatting and whitespace normalize; wording, values and links remain
significant. A copied large table causes a recoverable completion error rather
than deleting content. `repeat_output_instruction` can cite an exact positive
instruction in the assignment or a saved clarification requesting the complete
content in both places. Ambiguous instructions to summarize in chat do not allow
this exception. Near-duplicate prose is addressed by the writing instructions,
not semantic matching.

The per-turn Output action continues to open that turn's published revision.
Publication retains the existing lease, source-version and atomic-write checks.
Presentation tests live in `tests/live/concise-handoff/`; they are distinct from
independent legal-discovery evaluations.

### Initial issue planning

Shared controller and analysis guidance asks which missing facts, prerequisites,
exceptions or conflicting evidence could change a consequential conclusion.
General substantive work can use `save_gap_plan` to save an initial assessment.

Set `WORKSPACE_GAP_PLAN=1` for new-run issue planning. Admission classifies the
user request using its wording, accepted assignment context and authorized
document metadata. It records the classification and reason in `_gap_plan`.
The request field `gap_plan_scope` accepts `auto`, `substantive` or `narrow`.
Retries reuse the decision and comparison generators inherit it.

Substantive legal requests require an early saved plan and enable research
follow-up tracking. They do not require saved-draft review. Requests for only
citations, quotation accuracy, formatting, descriptive summaries or clause
wording receive the narrow classification. Mixed requests seeking legal advice,
merits assessment or drafting receive substantive review.

Task depth and source restrictions are separate decisions. A substantive
assessment can be limited to supplied documents; a citation-only request can
allow public-source research. Uploading documents alone does not restrict
research. Admission recognizes noun-form requests such as “an assessment” or
“an analysis,” as well as verbs. Supplied-only wording includes counted uploads
and references such as “these materials.” Later explicit outside-research
permission can lift an earlier restriction; a later supplied-only instruction
can impose one. These deterministic wording rules remain bounded heuristics,
not general natural-language understanding.

The controller can read and search supplied sources to orient itself. It saves
the issue plan before external research, substantive analysis or drafting.
Each material candidate identifies a question, its consequence and the next
useful check. Saving the plan opens a research follow-up for each material legal
question. An empty list is accepted with an explanation of the reviewed scope.
Supplied-materials-only restrictions are checked before external retrieval.

The plan remains visible through compaction and Retry. Ordinary reads advance
the investigation. Assignment clarifications and changed source versions require
a current plan, and new material questions can be added while retaining prior
identifiers. `explicit_inputs.source` accepts only `assignment`, `user request`,
an authorized uploaded filename or file ID, or an artifact ID returned by a
successful original `read_sources`/`read_authority` call. Editable draft aliases
(`current_draft`, `working_draft`), generated drafts, analyses, search results and
navigation artifacts are not factual record sources; current draft state belongs
in `objective`/`scope_limits` and section/page locations belong in `item`.
Rejected source references remain recoverable observations with the failing field
path and grouped choices; they do not save partial plans or open follow-up
questions.

Material-bearing operations (`analyze_material`, `create_draft`, `revise_draft`)
reject navigation-state artifacts (`source_search`, `search_response`, reading
sessions/cursors/pages/observations/reviews) as materials or targets. Search
responses do not expose the search-page artifact ID to the controller. Rejected
calls return one aggregated error listing every invalid field path and ID,
available uploaded sources/original reads, and valid selections already supplied;
the controller removes invalid IDs from `material_ids`/`target_ids` and matching
`material_uses`, reuses already supplied valid choices, or calls `read_sources`
with original file ranges first. Legal source search accepts `research_id=null`
to begin from an issue question. An optional saved-draft review receives the
latest plan and original evidence and accounts for each material issue. Its
reference is bound to that plan.
Delivered work includes the verified follow-up findings and remaining limitations;
presentation version 1 permits answered findings in Output and keeps unresolved
limitations in the reply.
These checks establish recorded coverage and provenance. The models assess
materiality and substantive support.

## Model settings

Each run carries one role-based settings snapshot: `preparation`, `controller`,
`analysis`, `writer`, `research`, `search`, `utility` and `court_format`.
Defaults live in `config/models.json`; the run stores the
resolved provider, model and effort so retries do not change models.

There is no user-facing fast/deep mode. `gpt-6-luna` medium handles high-volume
and low-logic work; `gpt-6.2-sol` medium handles controller decisions, analysis
and drafting. Rows without a saved snapshot resolve the current
table; obsolete selector fields are ignored.

### Selectable models

`config/model_catalog.json` lists the models a user may choose in the composer.
A selection replaces only `controller`, `analysis` and `writer`; preparation,
search, research, utility and court formatting keep the configured defaults, so
compaction, the editor-write check, document preparation and the in-loop
`web_search` tool are unaffected by the choice. The run stores the resolved
selection in `data_json["model_selection"]` and reports it in run status.

The default entry is OpenAI and leaves the configured role table untouched, so
operator environment overrides still apply. An explicit non-default selection is
rejected at admission when its provider key is absent. Historical runs without a
selection resolve to the default.

OpenAI, DeepSeek and SubQ Savant share the Responses API adapter in
`backend/ai/providers/`; the transport is resolved from the model ID, so tool
execution, authorization, compaction and publication code is provider-neutral.
The adapter sends the smallest provider-native payload: OpenAI keeps `store`,
`include` and `parallel_tool_calls`, while the other providers omit them. DeepSeek
and SubQ keep their own default reasoning behavior, because sending an effort
value is only meaningful for the configured OpenAI roles. `temperature` is never
sent.

`backend/ai/token_budget.py` reads each catalog entry's context limit and output
reserve. An unlisted model keeps the legacy table, and an unknown model still
gets no preflight measurement or compaction, so new selectable models must be
registered in the catalog.

DeepSeek may return several tool calls in one response even when the request asks
for one; the runtime orders `complete_task` and `request_user_input` last so every
other call has a saved observation before publication or pause. A provider that
answers in text despite a required tool call receives one bounded corrective
request; a second text-only reply stops the step as a controller error instead of
publishing an unvalidated answer.

SubQ Snap (`subq-snap-1.3`) is a typed Decisions model (`POST /v1/systemone`),
not a text or tool model, so it cannot run an agent track. Optional comparison
judging uses it through `backend/ai/providers/subq_decisions.py`; it remains
outside the role table.

## Provider boundary

The harness depends on a small protocol: `decide(...)` returns a provider
checkpoint plus tool calls, and `structured(...)` supports typed helper calls.
The current release implements only `MODEL_PROVIDER=openai`. Provider-specific
reasoning/continuation state is stored in the step result and replayed, but tool
semantics, authorization, compaction and publication stay application-owned.
Adding another provider means implementing the protocol and proving checkpoint,
structured-output, tool-schema and budget behavior against the same offline
suites and live benchmark; it does not mean rewriting the loop.

Worker provider calls stream by default. A silent connection therefore fails as
an idle-read timeout within seconds and the attempt is retried inside the same
step, instead of occupying the whole Celery execution budget. The stream also
rechecks worker ownership and cancellation at a fixed heartbeat interval, so a
cancelled request stops paying for a response it can no longer publish. The
no-progress guard ticks on transport bytes as well as decoded events, so
comment-only SSE keepalives cannot hold an attempt open past its budgets.
`OPENAI_STREAMING=0` restores the unary request path. The streamed call still
returns the complete response, so checkpoints, usage accounting, structured
parsing and tool-call decoding are unchanged.

Provider calls have per-attempt and per-operation wall-clock budgets below the
Celery soft step limit (`PROVIDER_ATTEMPT_SECONDS`,
`PROVIDER_OPERATION_SECONDS`, and tighter writer budgets). Empty stream deltas,
idle events and transport keepalive bytes do not count as progress;
structured-output bytes are counted for live activity without exposing raw
JSON. Exhausting a budget raises a
recoverable provider error instead of letting the worker be killed.

## Extension points

- **New tool.** Add a strict argument model, an executor branch with scope checks,
  a description, and regression tests for invalid IDs and wrong kinds.
- **New domain.** Add instructions, tools, sources and evaluation tasks as a
  package; keep the decision loop and publication rules shared.
- **New document operation.** Return a candidate through the existing draft
  engine; do not mutate Output directly.
- **New evidence source.** Save it as an immutable artifact with a stable ID and
  a location note, then let the controller select it by ID.

The run engine uses a shared tool loop with optional publication checks. The
tool catalogue is registered by the application and each run uses one controller.

## Observability

Every decision and observation is queryable in SQL. A run can be reconstructed
from `agent_steps` plus `agent_artifacts`; the live benchmark additionally records
metrics, tool errors, retries, outputs, confirmed versions and download checks.
See the [live suite registry](../tests/live/README.md) for the recorded baselines.

### Live activity

While a step is running, the worker writes a throttled activity snapshot into
that step's `summary_json.live`: a short preview derived from the saved tool
arguments (purpose, resolved filenames, counts) and, for a streamed provider
call, the tail of the reasoning summary or readable text output. The snapshot is
not evidence, not an application record and is never used for authorization. It
is overwritten when the step finishes and replaced by the failure message when a
run stops.

The browser polls `GET /api/workspace/runs/<runId>` every three seconds. The
response includes a short `revision` digest of the run and step state; polling
with the previous `?revision=` returns `unchanged: true` without rebuilding the
step list while the run is active. Terminal runs always return the complete
payload. The worker flush is throttled to 2.5 seconds, so the two clocks are
independent and a poll never causes a write.

## Invariants to preserve

1. Save the request before dispatch.
2. One active run per conversation.
3. A worker writes only while it holds a valid lease.
4. Source snapshots and artifacts are immutable.
5. Tool arguments are validated against the current authorized scope.
6. Compaction replaces older history with a conversation summary; original evidence and purpose-specific notes remain saved separately.
7. Publication is atomic and version-checked.
8. Cancellation fences late results.
9. A recoverable error is an observation; an irreducible one stops the run.

### Source location capabilities and follow-up decisions

Document cards in the initial controller context and `list_documents` expose
`location_capabilities`, tied to the accepted `prepared_artifact_id`. Each
supported location kind has a status and, when known, a count of addressable
occurrences. `available` means saved structure supports that kind, not that a
requested label exists or is unique. `partial` means recorded structure is
incomplete. `unavailable` means this preparation supplies no usable index;
`unknown` means its metadata cannot establish support. These are separate from
text-extraction coverage. Counts do not list entire outlines or certify source
completeness. New preparations save the mechanically derived summary; historical
artifacts are inspected without rewriting them. Inferred headings and extraction
paragraph indexes are not native document locations.

Query generation depends on the information need. Read a resolvable requested
part without manufactured keywords; nonempty queries filter matching evidence
inside that part and do not ensure a complete read. When its index is missing,
the controller can discover candidate anchors using labels, headings, supplied
phrases, or observed vocabulary in an explicit selected-file search, then inspect
the original context. Topic retrieval can use supported synonyms, abbreviations
and other lexical alternatives, with no fixed candidate count. Different needs
stay separately attributable. Possible label forms are navigation clues, not
proof of identity. Comparison and summary of selected parts require enough
original reading; ranked hits alone cannot establish coverage.

Outcome reasons distinguish unavailable/unknown indexes, unresolved values,
unrecorded parts, ambiguity, and resolved locations without matching evidence.
They supplement existing statuses and source references. `restrict` never
broadens even when queries accompany an unresolved location. The controller can
choose a separate discovery search, direct reads, Python inspection or necessary
clarification. A retry is not mandatory. Clipped or missing context may warrant
more original reads; pending unchanged results may warrant continuation; absent
relevant evidence may warrant reformulation. These are choices, not a pipeline.

Working notes retain affected requirements, source/version references, reasons
and outstanding checks through compaction. Reading source scope, identifying
citations, finding external authorities and assessing their support are distinct.
A failed citation-occurrence mapping remains outstanding until addressed or
explicitly disclosed; later related searches or an overview do not complete that
original audit. Supported work may advance while other gaps remain open.

Automatic interpretation of paragraph labels, vector retrieval and
Python-generated citation anchors remain deferred. Purpose-driven reading and
coverage tracking do not establish native paragraph identity.

### Locator queries and generated extraction code

Lexical search tokenizes punctuation away: a numeric label can also match case
numbers, citations or page headers. Consider existing phrase matching when
supplied labels, headings or identifiers require punctuation or word order, or
inspect the source directly. Phrase hits remain candidate locations. Alternative
expressions for one target do not substitute for independently required targets.
Ordinary search noise is acceptable when useful evidence is present; choose
follow-up from missing information, context and pending delivery, without a noise
threshold, mandatory retry, or requirement to exhaust results.

The controller may generate Python suited to the observed layout. Non-spreadsheet
document inputs are canonical extracted text. Read with UTF-8 and `newline=""`
when computing offsets; preserve original text and line endings. Transformations
used for matching require a mapping back to original positions. Distinguish
candidate matches, displayed preview ranges and established passage boundaries.

Generated extraction code should account for every requested target and expose
missing matches, multiple plausible matches, and uncertain ends. Do not silently
select the first duplicate, skip a missing target, or extend to EOF merely because
an expected delimiter is absent. When the requested remainder is not established,
return a bounded preview and explain unknown boundaries. Layout assumptions such
as standalone labels and consecutive numbering need inspection; a unique label
alone does not prove paragraph identity. Successful execution is distinct from
successful extraction. Compare returned outcomes with requested targets and keep
unresolved gaps outstanding while supported work proceeds.

These are model instructions, not runtime-enforced semantic validation. The
Python tool retains its free-form JSON result and existing isolation, preview,
artifact and authorization behavior. No range-validation helper or universal
paragraph-extraction regex is introduced.

### Citation locations and attributed quotations

The extraction model used by `lookup_courtlistener_citations` identifies references using supplied
`unit_id`, `citation_as_written` and `occurrence_index`, retaining `kind`, nullable
`case_name` and nullable interpreted `proposition`. New strict responses also
contain per-mention `quotations`, `unattributed_quotations` and `limitations`.
Surrounding context is reconstructed by Python, not reproduced by the model.
Historical saved records remain unchanged and readable.

A **source unit** is an exact bounded portion of supplied extracted text with an
ID and original offsets. It is not necessarily a legal paragraph or PDF page.
The discovery prompt supplies the source text once through `source_units`; the
saved assignment and operation purpose are requirements, not additional source
text. The model selects the unit containing the first character of its returned
expression, even when the expression continues into later units. Selecting the
unit containing only its identifying number can fail validation. The guidance
requires faithful wording and checking adjacent units; it does not guarantee
that a model chooses correctly.

`occurrence_index` is the one-based position among matches of that same expression
starting in the selected unit. It does not count citations in general, page
numbers or reading calls. Rereading a unit does not increment it; another unit
has its own sequence. Longer documents use the same local rule within each
supplied extraction window. Durable source identity uses file/preparation version
and verified offsets; a changed source or unit partition requires fresh resolution.

A quotation is wording the selected document attributes to an authority, not an
arbitrary excerpt containing a reference. Its locator contains `unit_id`,
`quotation_as_written` and `occurrence_index`. `complete` remains an LLM
judgment with mechanical clipping checks. New quotations nested under a citation
require `attribution: explicit`: the document must clearly establish the
association, including ordinary legal citation notation. Proximity alone is
insufficient. Apparent authority quotations without a clear association remain
in `unattributed_quotations` with `attribution: uncertain` and a required nonblank
`reason` explaining ambiguity, missing context or OCR problems. Preserve visible
fragments with `complete: false`; never reconstruct unreadable wording.
Propositions describe the document's claims, not verified holdings.

Python enumerates literal and formatting-tolerant matches, maps them to canonical
source positions, merges equivalent occurrences in source order, and applies the
index within the supplied unit. It does not broaden to another unit or guess a
replacement occurrence. Existing window ownership and clipping safeguards remain.
The shared matcher tolerates whitespace/case/typography and invisible soft
hyphens, not spelling changes, semantic similarity or visible hyphen removal.

After locating a citation, Python extracts its original wording and up to 300
characters of context on each side within the supplied window, recording context
offsets and clipping. An independently identified quotation can be longer than
that excerpt. Case-name validation is separate: unconfirmed wording in the
excerpt neither invalidates a citation location nor proves absence from the
whole document. No authority-level name fallback converts an unconfirmed field
into source fact.

Quotation text is shared by source version and original range, with distinct
citation attributions retained. Identical wording at other positions or versions
remains separate. Source locations, metadata warnings, quotation resolution,
partial/unavailable text and attribution uncertainty travel to the controller
separately. Failures record attempted text, unit, index and candidate locations.
Citation-location coverage can complete while quotation limitations remain;
neither is a substantive legal-verification result.

Unclear-attribution reasons are saved per attribution entry, independently of
source-location success. Shared quotation text is stored once; result
`extraction.unattributed_quotations` entries reference its quotation ID and source
location with their individual reasons. A citation's `quotation_ids` contains
explicit associations only; internal/historical non-explicit attempts are
separately referenced by `unattributed_quotation_ids`, retaining the reported
association for inspection. They do not erase the citation or quotation wording.

Legacy inferred associations remain readable and are qualified as unresolved
on deep-copied reporting views; original artifacts and source-based IDs are
unchanged. Reasons remain visible in citation-review reporting even if a later
overview omits the quotation. Counts describe the latest extraction observation;
previous unresolved attribution issues remain listed. The controller inspects
reasons and chooses further reading, research, notes or a qualified finding. No
automatic retry or new quotation-completion gate is added. Existing unconfirmed
citation-location completion checks still apply. Extraction version 5 prevents
older checkpoints from certifying the explicit-only policy.

A resolved quotation establishes wording in the reviewed document only. The
controller may search primary opinions with that wording and compare alterations,
omissions, attribution and context. A search miss does not establish fabrication.
There is no automatic comparison workflow or separate quotation-verification LLM.
The extraction plan version prevents old checkpoints certifying the changed
operation. New citation detectors, eyecite-generated anchors and replacing
occurrence counting remain deferred.

### Candidate recovery across source interruptions

An interruption is intervening source text separating pieces of a reference or
quotation. The term does not mean that text is irrelevant or can be discarded.

When a valid citation/quotation locator has no complete match, legal extraction
can return source-exact fragment candidates. It does not classify or remove
headers, footers, stamps, footnotes or intervening body text. Complete literal
and formatting-tolerant matches retain their existing behavior. Invalid units,
nonpositive/noninteger indexes and out-of-range indexes on complete matches do
not trigger broader searches.

The reusable fragment utility normalizes a search view with original-position
mapping, indexes maximal leading whole-token fragments beginning in the supplied
unit, and looks for the exact remaining query tokens later in the same window.
It does not omit query words or repair inside-word breaks. Paired candidates
require known same/adjacent PDF pages and compatible document parts/table cells;
unknown structure permits leading evidence only. Unrecorded non-whitespace
content between blocks also prevents pairing. Geometric reading order remains
unverified. This is bounded candidate discovery, not exhaustive arbitrary-gap
matching.

Candidate groups share indexed trailing ranges rather than materializing a
cross-product of repeated fragments. Ranking prefers paired candidates, longer
leading fragments, smaller gaps, then source order; rank never establishes
identity. The original occurrence index is retained but not applied to fragment
candidates. No first alternative is silently accepted.

`interruption_recovery` reports candidate counts, source ranges/pages/blocks,
query-token coverage, source-exact fragment and gap text where it fits, and SQL
navigation references. The full intervening range stays inspectable. Large text
is explicitly marked `body_not_presented` rather than displayed as a misleading
complete excerpt. Additional recovery output defaults to **2,000 estimated
tokens including metadata** (`LEGAL_FRAGMENT_RECOVERY_TOKENS`). Omitted alternatives
are counted; their compact index remains in the research artifact's
`interruption_candidates` field. Original target text remains in its pinned
source artifact and file ranges; artifact JSON offsets and original-text offsets
are distinct.

A fragment is not a complete citation or contiguous quotation. Recovery keeps
the original location unresolved, quotation text unconfirmed, and completeness
limitations visible. The controller can inspect original ranges, use a verified
fragment for further research, or preserve a qualified finding in notes. There
is no required retry sequence, automatic acceptance tool or header-classification
step. Other phrase-reading tools are unchanged. Extraction checkpoint versioning
prevents earlier checkpoints from certifying this changed behavior.
