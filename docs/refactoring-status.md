# Implementation status and remaining work

## Current implementation

Workspace is a local document agent on Flask, SQLAlchemy, Redis and Celery, with
Docker-isolated Python execution. SQL owns run progress, saved sources, drafts
and publication. The controller chooses tools; the application enforces scope,
source versions, worker ownership, cancellation and context limits.

| Area | Current behavior |
| --- | --- |
| Local environment | Independent `dev-monica` configuration, ignored root `.env`, SQLite under `instance/`, owned Redis on 6390, frontend 3010 and API 5010. |
| Agent execution | Save each decision and tool result, execute one step per worker invocation, and resume saved work on explicit Retry. No fixed retrieval/drafting/verification pipeline. Provider calls stream with idle-timeout retry and lease heartbeats; compaction runs as its own step before the deferred decision. |
| Comparison generators and judges | Backend-only API runs two selected generators independently from one saved starting context, then optional selected judges over frozen inputs with explicit uploaded/external/generated origins. Oversized inputs split by response/Output; large inputs receive sequential reversed comparisons. Saved verdicts, partial failures, retry and cancellation leave Output/history unchanged. Adoption and frontend controls remain future work. |
| Run progress | The status endpoint exposes the running step's safe preview and throttled live activity, and supports a cheap unchanged response through a short revision digest; terminal runs always return the complete payload. |
| Source preparation | `attachment-blocks-v4` retains canonical extracted text, offsets and available native structure. PDF paragraph numbers and reading order are not inferred. Existing preparations are not rewritten. |
| Source search | Structured questions, lexical alternatives, phrases and locations; shared excerpts, request attribution, fair bounded delivery and repeatable SQL-backed continuation. |
| Document reading | Full/selective reading sessions for summaries, comparisons, style examples and reviews. Track returned, presented and note-linked source ranges separately. |
| Reading notes | Start useful notes early, update material changes and keep immutable revisions outside conversation compaction. A pre-compaction checkpoint requires a save or explicit no-change decision for unreviewed presented activity. |
| Context | Compaction starts at 80% of usable input. The conversation summary aims for 4k tokens but may exceed it when the complete input fits; actual complete-input overflow permits up to two shortening calls. |
| Legal extraction | Source-unit locators, independent citation/quotation locations, source-exact context, case-name warnings, explicit-only quotation associations and separately retained uncertain quotations with reasons. |
| Source interruptions | Return original fragment and intervening-text candidates; do not automatically identify headers, remove text or promote a fragment to a verified complete occurrence. |
| Legal research | CourtListener lookup, explicit opinion selection, readable-source caches, phrase alternatives and conservative reporter-page evidence. Primary-source support remains a separate assessment. |
| Drafting | Selected materials carry per-operation purposes. Create a full candidate, apply validated focused patches or a rewrite, retain versions, and publish atomically. |
| File delivery | Select exact generated-file IDs. Check identity and stored bytes; selected XLSX files also require readable formula results and no error cells. |
| Models | OpenAI adapter; `config/models.json` assigns controller/analysis/writer to `gpt-6.1-sol` and the remaining roles to `gpt-6-luna`, at medium effort. Runs freeze their settings. |
| Evaluation | Offline regressions use temporary resources and provider doubles. Opt-in live packs retain raw evidence, input hashes, model settings, failures and qualified quality judgments. |

**Canonical extracted text** is the saved parser output that defines source
positions. A **checkpoint** is saved execution or review state used to resume
work; a notes checkpoint is answered by the controller, not the user.

Current behavior is detailed in [the agent harness](agent-harness.md),
[architecture](architecture.md), [runbook](runbook.md),
[completion validation](completion-validation.md) and
[general drafting](general-drafting.md). Measured results are in
[validation records](workspace-replay-results.md) and the
[live suite registry](../tests/live/README.md); a completed run is not a legal
accuracy or exhaustive-discovery guarantee.

## Current limitations

- Native PDF paragraph identity, OCR correctness and missing content remain
  explicit limitations. Vector retrieval/reranking, automatic paper alignment,
  delegated readers, PDF/OCR table reconstruction and visual-layout imitation
  are not implemented.
- Citation-start guidance reduces avoidable mistakes but does not prevent every
  wrong unit or altered expression. New Python-generated citation anchors are
  deferred. Field-level uncertainty remains visible; follow-up is a controller
  decision rather than an automatic retry cycle.
- Exact artifact IDs can still be mistyped by a model. The application rejects
  unavailable or unauthorized IDs before material-using model calls; it never
  silently remaps them.
- Full document-text presentation does not establish comprehension, exhaustive
  issue detection or complete authority verification. Reading notes and audit
  outcomes record decisions, not a proof of semantic correctness.
- Open-research historical benchmarks may encounter later corrections or prior
  model knowledge. Exposure is recorded and disclosed; strict blindness and
  automatic independent-discovery credit are not claimed.
- Fuzzy draft patches, automatic long-document editing/rewrite orchestration,
  native Word-layout editing and automatic semantic approval are deferred.
- A second provider, dynamic skills/MCP installation, additional domain packages,
  production authentication/administration, monitoring, backups, load testing
  and deployment hardening require separate implementation and evaluation.

## Preservation requirements

Save requests before dispatch. Keep one active run per conversation. Recheck
source versions and ownership on reads, retries and publication. Only the current
leased worker may write. Keep source preparations, note revisions, candidates and
frozen evaluation records immutable. Publish draft, conversation turn, file
selection and completion state atomically. Cancellation must prevent late writes.

Use only this repository's independent database and services. Existing accounts,
documents and stored histories are not replaced to adopt these features. Private
source files, provider credentials, raw live artifacts and browser sessions remain
ignored. The private interview document stays local and is not part of the
published tree. Historical source-history backups under `instance/backups/`
remain private and must not be pushed.
