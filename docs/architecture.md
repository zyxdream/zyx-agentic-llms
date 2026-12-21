# Workspace architecture

The application remains one modular Flask service plus Celery workers. Redis carries jobs/results; SQL is the authoritative run and document store.

This page describes service topology and module boundaries. The controller loop,
tool authorization, context compaction, failure handling and publication
invariants are in [agent harness design](agent-harness.md). Installation and
operation are in the [runbook](runbook.md).

```mermaid
flowchart LR
 UI[React Workspace] --> API[Flask Workspace API]
 API --> SQL[(SQLAlchemy database)]
 API --> Redis[(Redis queues)]
 Redis --> Agent[Agent worker]
 Redis --> Prep[Document worker]
 Agent --> Controller[LLM controller / provider adapter]
 Controller --> Tools[Tool registry]
 Tools --> Sources[Prepared documents and retrieval]
 Tools --> Research[Web research / optional legal domain]
 Tools --> Python[Isolated Docker Python runtime]
 Tools --> Drafts[Document revisions and exports]
 Agent --> SQL
 Prep --> SQL
 Prep --> Storage[Private source storage]
 Python --> Storage
 Drafts --> Storage
 Beat[Celery beat reconciler] --> SQL
 Beat --> Redis
```

## Code map

- `backend/app.py`: Flask/local-auth/Celery factories and route registration.
- `backend/auth.py`: independent local accounts, hashed passwords, signed HttpOnly sessions and CSRF validation.
- `scripts/dev.py`: project-owned process lifecycle, ports and environment; never stops another project.
- `backend/config.py`, `backend/constants.py`, `config/dev-monica.json`: the local application environment.
- `backend/workspace/routes.py`, `backend/workspace_runs.py`: owned project/conversation/document APIs and saved run actions/artifacts.
- `backend/agent_tasks.py`: initialize, choose an operation, execute one saved operation, pause for clarification, and publish.
- `backend/workspace/execution.py`, `backend/util/workspace_service.py`: leases, recovery, freshness, cancellation and retries.
- `backend/workspace/comparisons.py`: comparison admission, shared starting context,
  two independent generator runs, saved results without chat publication, and recovery.
- `backend/workspace/comparison_judges.py`, `backend/workspace/comparison_judge_input.py`:
  saved judge calls, independent failures/retries, and input assembly preserving source origins.
- `backend/workspace/comparison_last_prompt.py`: judge-facing copies of captured
  completion inputs, exact-content references, source origins and compact document locations.
- `backend/ai/comparison_judge.py`: complete-input budgeting, structured text judges
  and native Snap choices over saved comparison results.
- `backend/ai/agent_tools.py`: validated tool arguments and execution against accepted source/artifact scope.
- `backend/ai/providers/`: provider contract plus the shared Responses adapter (OpenAI, DeepSeek, SubQ Savant) and the SubQ Snap Decisions client. `backend/ai/base.py` retains the transport and structured helper calls.
- `backend/ai/model_catalog.py`, `config/model_catalog.json`: selectable composer models, their providers, context limits and output reserves. A selection overrides only controller, analysis and writer; other roles keep `config/models.json`.
- `backend/workspace/state.py`, `backend/util/workspace_store.py`: auxiliary state and canonical document/conversation persistence.
- `backend/document_preparation_tasks.py`, `backend/util/attachment_parser.py`, `backend/util/prepared_retrieval.py`: durable source preparation and versioned retrieval.
- `backend/util/document_reading.py`: purpose-driven original reading, version-bound SQL navigation, presentation coverage and immutable working-note revisions. Uses existing run artifacts; no separate database or worker pipeline.
- `backend/util/reading_checkpoints.py`: records tool observations received by the controller and which were considered in note saves/reviews; requires a notes decision before compacting unreviewed reading activity.
- `backend/util/agent_context.py`: assembles controller inputs, preserves pinned reading notes, compacts older history into a conversation summary and checks the complete input budget.
- `backend/util/tool_errors.py`: shared error observations, retained diagnostics and controller-safe projections over existing SQL steps; no separate recovery pipeline.
- `backend/util/scoped_retrieval.py`, `backend/util/source_context.py`: structured source search, bounded shared excerpts, version-checked continuation and original-range reads.
- `backend/util/passage_references.py`: deterministic passage catalogues and exact text selection; callers enforce source authorization and models assess relevance. Reuses existing artifacts and tools.
- `backend/util/source_expansion.py`: expands recorded original passages through `read_sources`, with shared context-capacity packing, exact source-version checks and saved navigation continuations. External passage delivery reuses the legal reader's cache-only delivery helper; expansion performs no retrieval or model call.
- `backend/util/source_matching.py`, `backend/util/source_fragments.py`: formatting-tolerant matching with original offsets, and discontinuous source-fragment candidates that preserve intervening text without classifying it as a header.
- `backend/util/document_drafts.py`, `backend/util/document_exports.py`: shared uploaded/Workspace patch and rewrite authoring and export. `backend/documents/revisions.py` retains legacy helpers outside agent dispatch.
- `backend/domains/legal/`: optional legal tools, source readers, citation handling and court formatting.
- `backend/domains/legal/authority_mentions.py`: independently resolves citation/quotation wording against supplied source units; metadata and legal-support checks remain separate.
- `backend/util/python_execution.py`, `backend/python_runtime/`: the existing container execution boundary.
- `frontend/src/workspace/`: chat-first shell, per-project navigation, project dialogs, conversation, composer, optional inspector, and saved-result views.
- `frontend/src/upload/`: source preparation, transport, admission limits, and prompt-scoped exclusions.
- `backend/workspace/project_access.py`: shared project write lock for deletion versus new work/admission/retries.

## Request lifecycle

The API authorizes conversation ownership, captures an immutable prepared-source snapshot, and saves a `WorkspaceRun` before publishing a job. A worker conditionally claims that run with a lease. The model chooses a tool; its decision is stored. A subsequent worker executes that saved operation, rechecking ownership and cancellation before provider calls and writes. There is no fixed retrieve/draft/review sequence and no Celery chain/chord orchestration. When the next controller input needs compaction, one summarizer call runs in its own worker invocation and the saved decision is re-dispatched afterward.

Clarification saves the question and releases execution until the user answers. Completion atomically saves an optional selected document candidate and the durable conversation turn. Explicit retry resumes saved history; cancellation invalidates the worker lease so late results cannot publish. Beat recovers jobs whose SQL dispatch remains pending.

The backend also accepts explicit comparison requests. One `WorkspaceRun` owns
the conversation's active slot and two linked runs execute the existing agent
loop independently. Server-owned `_comparison` data identifies these records;
no schema change or upgrade of the existing database is required. Starting
documents, history, Output and model settings are saved before dispatch. A
preparation task assembles the common controller context once, then dispatches
both generators. Each generator saves its response/draft/files without changing
Output, canonical turns or conversation summaries. Comparison work is excluded
from other runs' document/research lists. Single-model requests retain their
existing admission, agent loop and publication behavior. Optional judge runs
start only after both generators complete and keep source origins explicit.
Their saved calls support size-driven splitting and sequential A/B reversal,
without publishing or choosing an overall winner automatically. Each model's
Output opens read-only in the right panel. A finished comparison blocks new
prompts and Output edits until the user adopts one result (immutable, with
response-only adoption when no draft exists) or discards it. See the backend API
and recovery behavior in [the agent harness](agent-harness.md#independent-generator-runs-and-judges).

Source preparations have their own independent checkpointed workers and queue. Those continuations are ingestion infrastructure, not the removed version-0 agent pipeline.

Document-reading sessions use saved source versions and original-text intervals.
Progress distinguishes text returned by tools, text presented in a successful
controller input, and ranges linked to controller-authored notes. None establishes
comprehension or exhaustive review. Search continuation and reading cursors are
navigation records, not evidence materials. A cursor is a server-issued reference
to a stable saved page; repeating it returns that page.

Purpose-specific notes are immutable revisions outside compactable history. When
older presented reading activity has no note-save/review decision, context
preparation gives the controller a save-or-confirm checkpoint before summarizing
it. This checkpoint is not a question to the user. The conversation summarizer
can replace history in the next input but cannot rewrite notes or original sources.

The sidebar and inspector hold only presentation state in per-tab session storage. Folder selection during project naming does not establish a filesystem connection. Project deletion refuses active runs or preparations and serializes with admission using a short project write lock. See [frontend behavior and validation](frontend-redesign.md).

## Continuous working draft and confirmed versions

Drafting follows one application-owned working candidate per request. Immutable
candidates remain saved, while only final publication changes Output. Explicit
manual saves and final publications retain confirmed snapshots for chat-requested
rollback. See [working-draft storage and boundaries](draft-versions.md).

Workspace revisions use the existing writer call to return text replacements or a
complete rewrite. The application validates and assembles a full immutable candidate
before the application advances the working reference. Unchanged revisions save no candidate.
See [editing and failure behavior](draft-edits.md).

The controller receives explicit per-operation material purposes and is guided to
assess the actual saved result before completion. Uploaded-first revisions use
accepted prepared text through the same editing engine. There is no mandatory
reviewer stage or task-specific drafting pipeline. See [general drafting](general-drafting.md).
