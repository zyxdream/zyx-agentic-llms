# General drafting and controller assessment

## Controller behavior

The existing controller uses a general reasoning loop: understand the request,
gather suitable material, create or revise, then assess fulfillment. It can repeat
or omit actions as the task requires. This is guidance for the existing agent loop,
not a fixed orchestration pipeline, new writing mode or additional classifier.
For nontrivial work it keeps a brief internal provisional plan and revises it
after observations or user answers; plan approval is not required. A review
request is read-only. Revision requires an explicit request or confirmation.

The original assignment and actual clarifications remain authoritative. The
controller is instructed to inspect actual working content with `read_sources`
when needed before completion; a candidate ID/title or save-success message alone
does not establish fulfillment. It can choose more reading, revision, clarification,
calculation or a target-bound `analyze_material` review. Saved-draft review
is optional for both legal and general drafts. The reviewer assesses the draft and
evidence when selected. A supplied review reference must match the saved candidate
and source context; no passing review record is required to deliver the work.
See [saved-draft review](agent-harness.md#saved-draft-review).

Shared response and draft guidance follows the user's actual purpose within the
requested form and scope, leads with the answer or most consequential finding,
and synthesizes evidence into explicit takeaways, implications and tradeoffs.
Descriptive headings, topic sentences and selective emphasis make the reasoning
easy to follow. Depth follows the request and evidence complexity, with no word
target or automatic truncation. This applies to general and legal work, including
creation and revision, independently of the handoff presentation setting.

## Passage selections in optional review

The optional saved-draft reviewer may select multiple `draft_passage_ids` and
`assignment_selections` rather than recopying text. The prompt supplies catalogues
for the exact saved candidate, original assignment and actual clarification
answers. The existing `evidence_ids` still identifies supplied original evidence.
Code resolves selected draft/user passages into separate `draft_excerpts` and
`assignment_excerpts`; the model explains their relevance and the required change.
Unknown/stale references, mixed quotation/selection paths and inappropriate bases
remain errors, collected with other independent validation issues. Genuine
omissions need no nonexistent draft selection. Original-source, assignment and
draft-structure bases retain their distinct requirements. Procedure version 4
supports selections; historical procedure versions 1–3 remain valid under their
existing freshness checks. Review is not required for ordinary completion.

## Consequential issues and disagreement

Ordinary analysis and writing receive a compact, read-only projection of the
latest saved issue plan and research questions, when those records exist. It
contains current question revisions, findings, limitations and source references,
not source bodies, repeated quotations or read histories. The controller still
selects original evidence through `material_ids`. `issue_context_refs` on existing
operation records identifies the exact plan and question revisions supplied.
An unchanged write returns these references without saving another candidate.

This generated context is fallible working material. The assignment and actual
user clarifications determine the task; original passages support conclusions.
Analysis may identify an additional consequential question or disagree with an
earlier interpretation. Writing returns consequential disagreements and relevant,
source-supported findings left unapplied because of editing scope separately in
`context_conflicts` (`reference`, `explanation`), including unchanged writes. They
are saved as operation metadata and returned to the controller, not inserted as
process commentary into the document. Older writer results without this field
mean an empty list. Prefer an existing question or plan reference; when none
exists, reference an already supplied analysis or source artifact. No research
question is created merely to report an omission. Different wording or a finding
irrelevant to the current assignment does not require a conflict entry.

For supported findings material to the requested work, the controller specifies
the concrete change and its appropriate location, preserving conditions,
acceptable alternatives and practical consequences. A citation or generic
instruction to check compliance does not replace an actionable finding. The
writer places necessary detail once within the permitted scope and preserves
unrelated wording. For legal work, procedural-proof and other counsel-action
details belong in a requested assessment or checklist when appropriate, while
filing conventions remain intact. Neither the writer nor the controller creates
an unrequested checklist or appendix to bypass editing restrictions.

Existing inspection of changed passages checks that the intended material
findings and necessary actions survived. If the finding remains correct but the
draft omits it, correct the deliverable without reopening or rewriting the
finding. Use a focused correction and do not repeat an equivalent unsuccessful
edit without reassessing its cause. Normal exact-target recovery after a failed
text replacement remains available, as do later supported corrections. There is
no numerical repair limit, automatic retry or required new inspection call.

Conflict feedback does not automatically change a question, retry a call or block
publication. The controller assesses it against the original evidence already
available; feedback alone is not proof. When it accepts a supported correction
that materially changes a saved research finding, it saves a new revision of the
same question and applies the correction to the affected deliverable. Prefer
updating the finding before the next drafting call so that call receives the
corrected context. If the correction is confirmed while inspecting the revision,
update the finding before completion without editing an already-correct draft
again. The final handoff preserves the selected Output's material conditions and
qualifications rather than introducing an unsupported exception or recommendation.

A wording-only edit or a qualification that leaves the recorded finding accurate
does not require a finding update. Unsupported feedback leaves the finding
unchanged. If no corresponding question exists, do not create one merely to
synchronize records. Confirmation needs no additional read or research call when
the available original evidence is sufficient; obtain more evidence only when
needed and within the permitted scope. An answered question can be explicitly
reopened with `attach`, the same successful original-read artifact and
`replacement_reason`, then corrected with `resolve` and an exact supporting
quotation. Prior revisions remain immutable; later-user-scope exclusions remain
protected. Ordinary repeated attachments without an explanation remain no-ops.
This reuses existing record-save operations; it adds no research or review stage,
model invocation, publication gate or automatic synchronization.

Early plans are provisional. Subsequent original reading can reveal an unmet
condition, conflicting evidence or an omitted requirement. A substantive
assessment should apply its practical consequence; a narrow citation, quotation
or formatting request stays within that requested check. No fixed issue quota,
additional review stage, semantic agreement validator or mandatory saved-draft
review is introduced. Neither the context handoff nor exact citation accounting
guarantees discovery or correct application of every important issue.

## Material purposes

`analyze_material`, `create_draft` and `revise_draft` retain `material_ids` and
`material_uses`: records with `artifact_id` and a free-text `purpose`.
`analyze_material` also carries `target_ids` for the subject under review.
Model-facing calls include the list; older saved calls missing it are
normalized to an empty list without changing their saved arguments. Supplied
references must name selected materials or analysis targets and have nonblank
purposes. Prefer one combined entry per reference. Repeated entries for the
exact same reference are
accepted: distinct descriptions are joined with newlines in first-seen order,
and identical repeated descriptions appear once. Original wording is preserved;
no model call, summarization, priority inference or conflict resolution is added.
Different references are not merged. Invalid types, blank descriptions and
unselected references remain errors.

For example, one read result may contain Cedar client notes and excerpts from a
separate Answer. Two purpose entries, “Use Cedar notes for facts.” and “Use Answer
excerpts for style only.”, become one entry retaining both descriptions. This
normalization applies to analysis, creation, revision and verification before
material handoff. The recorded raw tool arguments remain unchanged; supplied
material envelopes and saved operation metadata contain the combined purposes.
No fixed role enum or automatic classification is introduced.

The server resolves selected IDs, adds `use_in_this_operation` to copies of their
material envelopes and saves resolved usage metadata with the operation artifact.
Purposes are per operation; they never modify the underlying source/artifact or
become permanent file roles. Moving draft references resolve to exact candidates
for the saved metadata. Omitted purposes remain unspecified. Analysis, writing and
verification receive guidance to use these purposes under the original request,
keep source contents as data and avoid copying unrelated facts from style examples.
The conversation summary preserves requirements, purposes and outstanding checks.
Task notes separately supply the latest brief, open questions and optional
session-linked scope information. Notes are task-level working records, not
original evidence; detailed entries and original passages are selected explicitly
when needed. A note may be linked to a `read_documents` session or left
unlinked for targeted `read_sources`, saved-artifact or planning work.

A material recheck compares the inherited finding with adequate original context,
including its identifiers; an answered status is not confirmation. The controller
corrects a contradicted finding and affected deliverable, or retains uncertainty
when evidence is incomplete. It selects relevant original source artifacts for
the writer and carries material task constraints into research requests. Analysis
and writing explain how the available facts meet or fail consequential conditions
and retain those qualifications in the recommendation. These are assessment
instructions, not a mandatory review stage, output template or length limit.

Authority research records are cumulative snapshots. When one operation selects a
snapshot and its ancestors or siblings, the server keeps the most complete snapshot
in that lineage and re-adds the distinct passages read in the dropped branches. The
requested `material_ids` stay in the saved arguments, while `resolved_material_ids`
and `material_resolution` record what reached the model and why. Dropped snapshot
bodies are repeated source metadata; read passages remain the evidence. Separate
research lineages are never merged.

If the resolved set still exceeds the model context budget, drafting, analysis and
verification return a recoverable tool error instead of stopping the run. The error
names the request estimate, the allowance, per-material and per-kind token totals,
and the applied resolution. The controller can retry with fewer materials. A request
that cannot fit even without supporting evidence stops the run. Controller input
overflow first uses the existing history-compaction and bounded summary-shortening
path; see [context management](agent-harness.md#context-management).

Material IDs are validated before the writer or analyst is called. Correcting a
rejected ID requires another controller decision and material selection, but it
does not redo completed research or discard an existing draft. A later successful
`revise_draft` may apply focused replacements; it need not regenerate the whole
document. The saved operation records `editing_method` and replacement count.

## Skill fragments

`analyze_material`, `create_draft` and `revise_draft` accept `skill_ids` from the
`load_skill` catalogue. Selected drafting sections append after the base drafting
instructions and, for legal work, after the legal drafting addendum. General
source guidance remains present. Analysis sections append after the general
analysis and any legal analysis addendum.

An empty `skill_ids` list leaves the operation prompts unchanged. Unknown IDs and
legal skills under disabled legal capability are rejected before the provider is
called. Duplicate IDs render once, in requested order. The applied IDs are saved
with the analysis or draft artifact. Skill sections are procedure, not evidence;
they do not replace general or legal guidance and cannot grant tools or
permissions.

Active controller procedure is separate from `skill_ids`. It is scoped to the
current run and re-injected after history compaction; it does not enter analysis
or drafting prompts unless the controller selects that skill for the operation.
Legal controller procedure is split by task: `legal-core` frames and routes,
`legal-authority-research` covers discovery and source reading,
`legal-citation-review` covers audit judgment, `legal-quotation-review` covers
quotation fidelity, `legal-source-referencing` covers pinpoints and page
evidence, and `legal-drafting` adds document procedure. The legal domain
addenda remain `LEGAL_ANALYSIS_GUIDANCE` and `LEGAL_DRAFT_INSTRUCTIONS`; the
`legal-drafting.drafting` fragment only adds procedure not already present
there.

## Factual corrections and requested edits

Follow user-requested revisions, including new facts supplied by the user, without
requiring external verification merely to edit. Do not describe those changes as
independently verified. A request to check accuracy does not establish an error.
When the controller independently claims content is factually wrong or misrepresents
a source, it must quote the original wording, explain its proposed correction and
select supporting source passages through existing `material_ids`. Include the
original passage if it is outside the editing target. Prior generated conclusions
are not supporting evidence. Insufficient support calls for uncertainty, not a
definitive factual correction. Before instructing a source-based correction, it
classifies the alleged defect as a contradiction, overstatement, omission or
clarification. Permissive or conditional wording is a sufficient condition, not a
requirement; the controller may state that the original is wrong or imposes the
requirement only when it affirmatively says so. Clearer or narrower wording is a
clarification, not a confirmed defect.

The shared writer/reviser instructions require comparison against the exact original
and selected evidence. If a generated instruction misstates the original or exceeds
the evidence, preserve or qualify that point while completing other requested edits.
This is model guidance, not a deterministic substantive-correctness check. There is
no new tool field, research sequence, completion gate or reviewer call. Mocked tests
check instruction delivery, original/evidence handoff and ordinary edit compatibility;
actual model compliance requires a focused live evaluation.

## Shared editing

The first revision of an uploaded document uses the accepted prepared source's
exact extracted text as canonical Markdown. Filenames, page labels and provenance
stay outside the editable body. Both uploaded-target `revision_mode` values
(`general_revision` and `preserve_original`) are compatibility names for the same
validated patch/rewrite engine. Workspace targets continue to use `general_revision`.
The old agent paragraph-selection/edit/reconstruction branch is no longer called;
legacy shared utilities remain available but are outside agent dispatch.

The resulting candidate retains the source/preparation references. There is no
extra import candidate or visible editor write before final publication. Importing
an unchanged uploaded body can still create the first result candidate because
that body is not yet the Workspace working draft. Subsequent unchanged revisions
remain no-ops. Original upload bytes/text are never edited, and all later revisions
continue from the application-owned working candidate.

## Validation and boundaries

Tests cover material handoff to analysis and writing, free-text purposes,
invalid references, legacy omissions, source immutability, per-operation reuse,
resolved draft identities and compaction/reload. General controller replays cover
style-plus-facts requests, executive briefs, source responses and plain-language
writing without dedicated task branches or mandatory review calls. Uploaded-first
checks cover both aliases, atomic rejection, cancellation, source identity and
follow-up editing. A real Redis/Celery replay reads the saved draft before finishing.

These mocked checks establish data flow and application behavior, not live writing
quality or latency. Native Word layout, fuzzy patching, automatic long-document
editing/rewrite orchestration and specialized semantic completeness validators
remain deferred. Query-free long-document reading and progress tracking are
implemented separately; they do not guarantee that an entire rewrite fits one
writer call. Context limits
still apply without silent truncation or a fallback to the retired editing path.
No frontend changes or database migration are required. Existing accounts, stored
documents, candidates and confirmed version history are retained.

Recorded live and deterministic results are indexed in the
[evaluation registry](../tests/live/README.md) and
[validation records](workspace-replay-results.md). Those measurements are dated
observations, not guarantees for every document or model.

## CourtListener court information

Citation lookup returns CourtListener case-identification sources directly, as well
as retaining the complete saved research record. Existing court values are kept;
an omitted court stays null. Available `headmatter` is preserved as readable
`case_header`, with `case_header_source` recording the response URL and field.
No court is inferred from that text by the backend and no additional docket/court
requests or model calls are introduced. The controller can use an explicit court
designation in the identified decision's header as evidence.

The header and other identifying information accompany opinion choices, passages,
and selected analysis/drafting/verification materials, separately from opinion
text. Body offsets, matching, pagination and download-cache identities do not
change. New snapshots can fill missing source information; existing values and
conflicting provider observations are retained, and historical artifacts remain
unchanged. Older artifacts without the optional header fields remain readable.

Controller and helper guidance requires evidence for court assertions and treats
uploaded parentheticals and prior generated statements as claims to check. Court
identity does not establish quotation accuracy or support for a legal proposition;
the controller still chooses subsequent source reads and substantive checks.


## Citation-review completion accounting

Current-request `lookup_courtlistener_citations(mode="audit")` calls declare source-version and
range-specific review scopes. Lookup saves and returns stable `review_items` for
identified citation uses. Overlapping selections deduplicate the same original
occurrence; different uses remain separate. Provider references without confirmed
original locations remain unresolved discovery items. Discovery limitations stay
visible. Searches and overview lookups do not expand these scopes automatically.

`complete_task.citation_review_results` supplies one `review_item_id`, `status`
(`assessed` or `unresolved`), nonblank `finding` and `evidence_ids` list per item.
Assessed findings require saved original-source/passage or research evidence;
unresolved entries may have none. Reads alone never create an assessed outcome.
Missing/duplicate/out-of-scope items or unauthorized evidence return a normal tool
error before publication. The controller can investigate or explicitly disclose
unfinished work, then resubmit the complete outcome list. No tool order or extra
reviewer call is imposed.

Accepted outcomes are saved in completion/turn metadata and rendered as a coverage
table in the final chat response. The authored Output draft is left unchanged.
Accounting completeness does not certify legal correctness, exhaustive discovery,
the model's scope selection or the accuracy of a later rewrite. Ordinary drafting
and overview research keep their behavior; old calls missing the new field are
normalized to an empty list. Historical artifacts are never rewritten. Citation-review
accounting is independent of the source-navigation guidance below.


## Ordered alternative queries and source navigation

`read_authority` accepts `alternative_queries`, an ordered list; `[]` keeps the
single-phrase behavior. New strict tool calls supply this field; older saved calls
missing it default to `[]` without changing their recorded arguments. Blank entries
and nonempty alternatives with `query=null` are rejected.

The reader searches the original `query` first, then each alternative from the same
input `start`, stopping at the first successful phrase. It returns and saves one
original-source passage within the existing passage-size limit. Alternatives reuse
the existing formatting-tolerant matcher and downloaded source cache; they do not
introduce automatic query generation, another model call or semantic matching.

Results retain `query` and add `original_query_found` and `matched_query`. For an
alternative success, `match_found=true`, `original_query_found=false`, and
`matched_query` identifies the alternative. Finding an alternative locates related
discussion; it does not validate the original wording or legal proposition. If all
phrases miss, no passage is saved and match positions remain null. New fields are
null when no phrase search occurred, including plain reads, opinion selection,
unavailable sources and exhaustion. Historical artifacts remain readable unchanged.

`match_start` and exclusive `match_end` always identify the original-text span for
`matched_query`. Find another occurrence with that phrase as `query`,
`alternative_queries=[]` and `start=match_end`. Read the next passage with
`query=null`, `alternative_queries=[]` and `start=next_start`. Different phrases
may require restarting at zero. Matches and misses cover only the suffix searched.

Controller guidance suggests shorter terms, surrounding text and useful existing
sources after misses, before repeating broad research. The controller still chooses
its next action; no fixed research sequence or automatic citation assessment is added.
Offline replays establish retrieval and metadata behavior. Live adoption,
latency and substantive correctness require separately recorded evaluation.

## Published reporter pinpoints

A pinpoint copied from an uploaded brief or generated draft remains a claim until
reliable opinion evidence locates the relevant passage on that reporter page.
Explicit matching reporter pagination may establish the pinpoint. PDF positions
and character offsets do not, and the agent must not convert them into reporter
pages. The same shared guidance reaches the controller, analysis, writing,
revision and verification calls.

Successful `read_authority` observations and newly saved passages include a short
`location_note` explaining this distinction. The note is metadata outside the
original text: existing text, locations, match positions, pagination and source
cache text stays unchanged. Optional metadata enrichment creates a new cache copy;
historical artifacts remain readable and are
not rewritten. The note does not assert that page evidence is absent from the body.

When evidence is insufficient, report “not verified from the retrieved sources,”
retain supported substantive findings and the case link, and omit or qualify the
unverified pinpoint in the agent's own supporting citation. Preserve the original
citation when describing what a document claims. Missing evidence does not
establish fabrication or invalidity; a contradiction requires supporting evidence.
No automatic page inference, new verification status, additional reviewer call or
mandatory research sequence is introduced.

Portable direct-opinion fixtures cover Naranjo's explicit `*1469` evidence, the
same quotation without page markers, and Reaves without reporter pagination.
Mocked tests verify evidence/guidance delivery, unchanged offsets/cache reuse and
historical compatibility. They do not establish live model compliance; focused
live results are preserved separately from the earlier frozen benchmarks.


## One source-based review

Quotation wording, support in context and published-page location are separate
conclusions within the existing citation-use finding, sharing the same opinion
cache and passages. Page evidence is supplemental; missing pagination does not
invalidate supported content findings. The shared source guidance reaches the
controller, analysis, creation, revision and verification. It distinguishes an
unperformed check from one attempted without enough evidence, and does not require
an extra review call. Review accounting and uploaded-source location safeguards
remain unchanged. See [published-page evidence](authority-page-evidence.md) for the
optional metadata flag, provenance, immutable caches and validation boundaries.


## Visible draft word count

Existing create, revise, restore and draft-read responses include `draft_word_count`.
It describes the complete resolved draft, even when `read_sources` returns only a
character-range excerpt. Unchanged operations also return the current count. The
returned artifact/revision identifies the document counted; after edits, use the
new revision's count. Non-draft reads do not gain this field.

The helper parses Markdown with the existing CommonMark, table and strikethrough
options. It counts visible headings, paragraphs, lists, table cells and code using
`\b[\w’'-]+\b`. Link labels count, hidden destinations and reference definitions
do not. Image markup/alt text, formatting delimiters, generated list markers and
code-fence language labels are excluded. Inline formatting does not split a word;
blocks, table cells and explicit line breaks remain separated. A literal displayed
URL is visible text and follows the same counting rule. For Markdown drafts, a
separate metadata title is excluded; legacy section headings/titles count when
the existing adapter renders them into the document body.

This is Workspace's convention, not a guarantee of identical Microsoft Word or
court-specific counts. Counts are derived response metadata outside the saved
body. Document text, serialized read offsets, stored artifacts and historical
versions are not rewritten. The controller uses the supplied count for user-requested
length checks rather than counting raw Markdown URL fragments. No automatic edit,
publication condition, extra model call, new tool or migration is introduced.

Word-count regressions use saved Markdown, including a Coomer candidate counted
as 855 visible words. Frozen benchmark artifacts remain unchanged. Live results
are recorded separately in the evaluation registry.
