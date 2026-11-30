# Source, context and spreadsheet reliability

This document summarizes application safeguards and their limits. The controller
chooses follow-up; Python validates source positions, identifiers, saved-state
ownership and file readiness. These checks do not establish semantic correctness.

## 1. Blocked research pages

HTTP 200 alone does not establish readable source content.
The source reader recognizes conservative combinations of a gate-like HTML
title and instructions addressed to the visitor. Ordinary articles discussing
access restrictions remain readable. It checks both new retrievals and old cached
HTML without modifying historical artifacts.

Blocked reads return the existing unavailable/error shape plus `source_blocked`,
requested/final URLs, available title/status, and retrieval time. They create no
new passage or phrase-match position. HTTP errors retain their status codes.
The controller is guided to change source or disclose incomplete coverage.
Search summaries/citations and the separate phrase/chunk positions are retained.
Search ranking and completeness of current legal research remain model/provider
evaluation concerns; recognizing a block does not establish legal currency.

## 2. Avoidable result and reference errors

The isolated runtime normalizes nested date/datetime result values to ISO strings,
preserving offsets. Unsupported objects and non-finite numbers still fail
explicitly; there is no blanket string conversion. Module imports remain local
to each fresh Python call. `recalculate_workbook` returns a Path, which must be
converted explicitly if included in the JSON result.

Displayed research source, citation, and discovered-link references carry the
matching research snapshot ID. Existing IDs and top-level fields remain available;
saved query/source records are not rewritten. Authorization and mismatched-pair
rejection remain intact. Read guidance explains both valid target forms. Writer
guidance also prohibits invented generated-file download links.

These changes reduce specific avoidable failures, not all model-generated errors.
Syntax errors, missing imports, and incorrect document IDs still require visible
correction through the existing loop. No hidden repair or identifier remapping
was added.

## 3. Workbook input/output checks

The runtime's `check_workbook` helper applies nominated input changes to disposable
copies, recalculates with the existing engine, compares independently expected
outputs, and reports formula errors. It rejects formula replacement as an input
change. The source and delivered workbook remain unchanged.

The controller chooses the business expectations and relevant primary controls.
Dates should drive elapsed periods unless the user explicitly requests a fixed
period. Metadata-only dates and fixed assumptions require clear labels and
refresh instructions. A passing rate check does not establish date sensitivity
or full business correctness. Failed comparisons are structured findings for
correction/disclosure, not an automatic formula rewrite or publication policy.

## 4. Selected text fitting

`recalculate_workbook(..., fit_text_ranges={sheet: [range]})` optionally wraps
selected plain-text headings, summaries, and notes and increases insufficient row
heights using Calc measurements. A temporary unmerged measurement cell supports
merged text. Column widths, data, formulas, and larger existing heights remain
unchanged; the temporary sheet is removed before export.

The controller is instructed to finish wrapped text ranges before delivery and
inspect the final recalculated file. Choosing this helper and choosing meaningful
checks remain agent decisions. A formatting-only script that bypasses
recalculation can lose cached values even while preserving formulas. Native Excel
and rich/rotated-text rendering still need visual evaluation. No automatic global
restyling, column deletion, or mandatory extra model call was added.

See the [runtime contract](../backend/python_runtime/README.md) for examples.

## Final-file verification gap

Checking a scratch copy does not verify the delivered XLSX. The server checks the exact
selected file before completion and rejects unreadable workbooks, missing formula
results and Excel error cells through the existing recoverable tool-error loop.
It rechecks file identity/hash under publication locks and records the successful
report with the completion. Checking a different copy cannot satisfy this gate.
See [file delivery](file-delivery.md#selected-excel-file-readiness) for limits and
failure behavior. Business-rule correctness, cache freshness and visual quality
remain separate evaluation concerns; this adds no model reviewer or forced research.

## Source locations and independent fields

Legal extraction returns a supplied source unit, copied expression and local
occurrence index. Python tries literal and formatting-tolerant matching, retaining
positions in unchanged canonical text. A source unit is a bounded exact text
portion, not necessarily a native paragraph. The occurrence index selects a
repeated expression within that unit; it does not count reading calls.

Citation location, case-name wording, quotation location/completeness, attribution
and support in a primary authority are independent. A failed field does not erase
verified fields. Linked quotations require explicit association in the document;
unclear associations retain separate reasons and source evidence. Source
interruptions produce inspectable fragment/gap candidates without deleting text
or automatically claiming a complete match. The controller decides useful
follow-up; an unlocated citation cannot be marked assessed in an audit.

## Reading notes and context

Query-free reading tracks returned, presented and note-linked original intervals
against source versions. Purpose-specific notes start after useful reading and
retain findings, uncertainty and unfinished checks. Before compaction removes
presented activity without a notes decision, the same controller saves an update
or confirms no update is needed. These review records do not prove comprehension.

The conversation summary is separate from reading notes. Its 4k size is a soft
target; the complete input must fit the configured model window after response
reservation and safety margin. If ordinary history compaction cannot achieve
that, up to two summary-shortening calls are attempted. Successful shrinking
work is saved for retries. Notes, original sources and earlier immutable revisions
remain available. See [the harness](agent-harness.md) for exact interfaces.

## Validation and remaining limits

Tests cover blocked-source reads, matching and original-offset mapping, independent
field preservation, legacy records, source interruption candidates, note receipts
and checkpoints, compaction recovery, exact material IDs, and selected-file checks.
Opt-in Docker/Calc checks cover nominated input/output relationships, cache
readiness, text fitting and preservation of original files.

Live execution is recorded in [the registry](../tests/live/README.md). The completed
historical Sullivan review exercised over-target summaries and maintained notes;
it also retained unresolved locations, two access failures and a recovered
artifact-ID typo. Prompt guidance does not eliminate wrong-unit selection or ID
transcription errors. Historical open-web research may encounter later corrections;
benchmark exposure accounting is separate from application-wide source policy.
No test count, completed run or readable download establishes universal accuracy,
exhaustive review, legal currency or a latency guarantee.
