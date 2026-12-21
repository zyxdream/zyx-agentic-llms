# Published-page evidence for quotations

CourtListener source caches preserve explicit `span.star-pagination` boundaries.
When the already-returned HTML and case citations identify one publication, those
boundaries can be returned immediately as page evidence. The
reader extracts text and boundary positions together. It does not align HTML
positions to a different plain-text representation. A Lawbox publication heading
can identify its citation among parallel citations; ambiguous streams, conflicting
labels, missing page sequences and unsupported formats remain unverified.

`read_authority` returns one excerpt with `page_evidence`: original page labels,
text ranges, boundary text and positions, next boundary or scope end, publication
citation, originating field, URL, opinion ID and source digest. Boundary evidence
may lie outside the excerpt; it does not imply that intervening text was read.
`matched_published_pages` maps only the matched original-text range, including an
alternative match, or is null when unsupported or when no phrase matched. Plain
reading can return page evidence without claiming a quotation was located.

The controller receives the evidence directly for general responses. It is also
saved with the passage; selecting that passage supplies identical evidence to
analysis, writing, revision and verification after reload. A short phrase match
never verifies a longer quotation or its legal application. Without sufficient
page evidence, report "not verified from the retrieved sources"; supported content
findings remain usable. Physical PDF pages and arbitrary asterisks are not reporter
pagination. Footnotes do not inherit main-text pagination.

Reading size follows requested original context and available controller headroom,
not a fixed excerpt length. Measured sequential reads return the remaining source
when it fits. Phrase reads use recorded surrounding pages/blocks or actual
paragraph boundaries. Capacity-required pagination measures the complete reading
observation, including page evidence and catalogue previews; the disclosed
12,000-character fallback applies only when controller sizing is unavailable.
There is no fixed character-based leading context. Page verification is independent
of these reading boundaries. Match offsets, alternative queries and cache reuse
retain their meanings. `next_context_chunk` supplies executable arguments to
finish a bounded context; `next_occurrence` still advances from the exact match.
Old caches and historical artifacts are not rewritten; missing retained
pagination remains unverified. No additional model call, migration or automatic
substantive review is added. Optional publication metadata resolution is described
below.

Validation uses a saved public Calpine Lawbox response plus mocked providers. The
fixture was retrieved from CourtListener opinions/1833489 on 2026-11-17; its digest
is checked by the tests. Tests prove evidence delivery, not live model compliance.


## Quotation, context and pinpoint findings

One citation use keeps one review item and the existing `finding`/`evidence_ids`
fields. Describe quotation accuracy, support in context and the published page
separately within that finding. For a paraphrase, assess attributed meaning rather
than quotation wording. Prioritize material wording/context checks over page-only
research unless the user makes pinpoint verification central. The controller
chooses its next actions; there is no required tool sequence or extra reviewer call.

A supported content finding may be `assessed` even when its pinpoint is unverified.
Say whether a page check was not performed or was attempted without sufficient
evidence. This does not relax the requirement that a citation whose occurrence in
the uploaded document is unlocated remains `unresolved`. A match, download or page
association never automatically creates a substantive verdict. Alternative matches
still do not verify the original wording; a short match's page does not locate an
entire longer quotation.

## Optional publication metadata

`read_authority.resolve_page_metadata` is explicit in new model-facing calls;
older calls default to `false` without changing the recorded arguments. False
prevents extra page-only requests, not the return of freely available page evidence.
An explicit true may make one logical CourtListener cluster metadata request for a
returned passage whose retained CAP markers need publication association. All-phrase
misses, exhaustion, mapped sources, web/PDF sources and historical caches without
retained boundaries do not cause that extra request or a body refetch.

The narrow CAP extension supports one stream marked `citation-index="1"`. It checks
the expected cluster and selected opinion's membership, then associates the archive
locator with exactly one distinct structured citation using CAP-compatible reporter
slug normalization, exact volume and first page. For example:
`law.free.cap.f3d.450/1132.3089622.json` identifies `450 F.3d 1132`.
It never uses citation-array order, citation type alone or page-number proximity.
Unsupported/conflicting metadata and ambiguous publications remain unverified.
Provider-marked HTML is retained even before association; it supplies both text and
offsets. Footnote isolation and consecutive-boundary checks still apply.

`publication_source` records the archive locator, pagination identifier, cluster
endpoint and metadata digest separately from the opinion-text source/digest.
`digest_scope` distinguishes a full metadata response from retained fields of an
already-available lookup observation.
Enrichment saves a new immutable cache with identical text, blocks and offsets.
The new research snapshot replaces the matching cache pointer and all its aliases;
historical snapshots/cache artifacts remain unchanged. Resolved and definitively
unsupported metadata are reused. A temporary failure leaves content readable, and
only a later explicit true may retry it. Older plain-text caches are not redownloaded.

The saved World Wide HTML and reduced cluster metadata fixture record their
provenance and digests in `tests/fixtures/authority-pinpoints/world-wide-provenance.json`.
They exercise association independently of citation ordering. Provider documentation:
[CAP reporter slug](https://github.com/harvard-lil/capstone/blob/develop/capstone/capdb/models.py),
[CAP pagination stream](https://github.com/harvard-lil/capstone/blob/develop/capstone/scripts/render_case.py),
and [CourtListener archive-path construction](https://github.com/freelawproject/courtlistener/blob/main/cl/search/management/commands/generate_cap_crosswalk.py).

Offline checks cover delivery, completion safeguards, association, cache replacement,
reload, failures/retries, legacy calls and prompt budgets. They do not establish live
model judgment or latency. Consult the [live registry](../tests/live/README.md)
for recorded cases and their tested scope.

## Cache fallback across saved research snapshots

When `read_authority` finds no matching cache pointer in the selected snapshot,
it checks existing caches referenced by other research snapshots in the same
user's chat. Reuse requires the same saved source ID and source identity, the
selected opinion, a successful readable full-source cache, and existing artifact
ownership/source-snapshot validation. Blocked, empty, foreign and mismatched
caches are skipped. For this fallback, a null CourtListener opinion selection must identify a sole
opinion (or an already specified opinion); multiple/unknown choices keep the
normal metadata-selection behavior. Web/PDF caches retain their source identity.

The newest eligible immutable cache is preferred, including later pagination
metadata enrichment. An existing pointer in the selected snapshot keeps its
normal precedence. The fallback adds a cache reference only to the new research
snapshot; old snapshots, cache bodies, text offsets and page evidence remain
unchanged. Reads still select and save an actual passage before it reaches the
controller or drafting tools. Reusing source text does not merge findings or
create a verification verdict. No model call, database migration or tool-interface
change is required; normal retrieval remains the fallback when no authorized
cache qualifies.

Offline regression coverage includes the frozen Pure C2/C3 snapshot structure,
with `Rule 405(b)` resolving to the saved page1138 evidence and no download.
Frozen benchmark files remain unchanged. Content review and page verification
remain separate; a successful live review does not certify every reporter pinpoint.

Regression tests cover source authorization, cross-snapshot reuse, publication,
working-draft continuity and prompt budgets. Live-case evidence remains separate
from these provider-mocked tests; see the evaluation registry.
