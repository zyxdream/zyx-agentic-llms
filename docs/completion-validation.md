# Citation-review completion validation

The controller chooses its research actions. When it declares a citation audit
scope using `lookup_courtlistener_citations(mode="audit")`, publication requires an outcome
for every identified citation use in that scope. An overview lookup records
examples and variants; it does not create an exhaustive occurrence audit.

Before each controller decision, `agent_tools.definitions(row)` generates a fresh completion schema from `citation_review.completion_options(row)`. The `review_item_id` choices are current required items; `evidence_ids` choices are authorized saved source/research artifacts, including eligible historical evidence in the same conversation. The lists use existing IDs. They are distinct from provider source IDs and authority IDs. Empty option sets constrain the respective arrays to be empty. Oversized enums are explicitly logged and described as a fallback to execution-time validation; legitimate choices are not silently truncated. Static `definitions()` remains available for compatibility.

`list_documents.citation_review` returns the current checklist, allowed statuses, evidence options, counts and discovery limitations. It reads SQL state without rerunning discovery or modifying prior snapshots. An unconfirmed source occurrence allows only `unresolved`; reading its opinion does not itself resolve the occurrence location.

For structurally valid completion arguments, `preflight()` collects all recoverable reference, duplicate, status, evidence and missing-outcome errors. Failure preserves `error` and readable `message`, and adds `code`, `issues` (field path, code, supplied value, explanation) and `missing_review_items`. Malformed arguments first return field-level schema errors. Raw calls remain saved. No partial outcomes are accepted, no IDs are guessed, and no publication occurs until all checks pass. Cancellation, source-version checks, ownership, working-draft selection and file-verification behavior remain enforced.

Citation location, case-name wording, quotation location/completeness, quotation
attribution and legal support are independent outcomes. Python preserves verified
fields when another field fails. Unclear quotation associations retain their
source evidence and individual reasons. Verified quotation wording does not
establish attribution or support in the primary authority. The unresolved-citation
location rule remains: that citation use cannot be marked `assessed`. There is no
mandatory retry of every failed field or separate quotation-completion cycle.

Completion-schema validity does not establish that a valid evidence ID supports a
finding. The controller must keep outstanding work visible, especially for
exhaustive reviews, and may investigate or explicitly disclose unresolved items.
See [extraction and field validation](agent-harness.md#citation-locations-and-attributed-quotations).

Offline tests cover citation-review schemas, controller handoff, independent
field preservation, legacy reporting, context budgets and publication safeguards.
Recorded completion failures are replayed without modifying frozen evidence.
Live execution and legal-quality judgments are recorded separately in the
[evaluation registry](../tests/live/README.md).

## Passage references for delivered research treatment

For the frozen handoff policy (still version 1), `research_application` accepts
multiple `draft_passage_ids` for the actual selected candidate, or multiple
`response_part_ids` from the same completion's optional `response_parts`.
The copied `excerpt` remains an alternative. Unresolved limitations must still
appear in the main response; withheld/unselected drafts and hidden-only text
cannot satisfy treatment. Multiple related questions may share selected text.
These checks establish delivered wording, not adequate reasoning or support.

`complete_task` accepts either the existing `response` string, or `response=null`
and `response_parts=[{key, text}, ...]`. Keys are unique local names; text is
arbitrary Markdown, concatenated exactly in order without inserted separators.
There is no required part structure, count or output-length limit. Common argument
normalization supplies the same response string to ordinary and comparison
publication; no preview/model call is added. Selected parts are cleaned using the
existing display cleaner and checked against actual visible final content.

`repeat_output_instruction.assignment_selections` may identify actual user text
instead of copying `reference` plus `quote`. Both legacy fields are null in
selection mode. Only individually contiguous original selections may be checked
together; disconnected statements cannot be assembled into permission. Existing
positive-instruction/negation checks remain active. Actual clarifications are
required; controller focus and assistant questions are not instructions.

Accepted presentation metadata is version 2, retaining separate canonical
excerpts and all research evidence references. Adoption also accepts historical
version 1 metadata under the same frozen response/candidate/outcome digest
checks. The frozen enabling policy, publication transaction, comparison ownership,
file checks and optional-review behavior remain unchanged.
