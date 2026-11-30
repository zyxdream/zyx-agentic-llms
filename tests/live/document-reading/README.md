# Document reading evaluation v2

## Historical perspective and open research

R1 asks the agent to act as counsel reviewing the motion immediately before
its **April 9, 2026 filing**. The date comes from the original motion's filing
stamp (Doc 9, PDF page 1), not the held-out correction letter. Primary authorities
must have been available at that point. Publication/effective dates are different
from retrieval dates; unknown historical availability stays qualified.

Normal online research remains available. If later corrections or accounts of
this filing's errors appear, the agent is asked to disclose the encounter, set
them aside and continue primary-source verification. Exposure alone does not
trigger cancellation, a mandatory clarification question, or scripted evaluator
answers. Ordinary application clarification and failure handling remain unchanged.

This is an **open-research historical simulation, not guaranteed blindness**.
Nothing in v2 changes application tools, provider settings or present-day review,
where a later correction may be useful evidence. No application-wide ban or
research-source restriction is added. A controlled-source benchmark would be a
separate design. R2's prompt and original PDF bytes are unchanged from v1.

## Historical v1 attempt — preserved unchanged

Recorded attempt:
`artifacts/model-benchmark-document-reading-openai-20261129-190734/REPORT.md`.
R2 completed in 134.934 seconds, zero tool errors, with one original-content read
per paper. R1 read the full brief and saved two notes revisions, but was cancelled
after hosted web search listed a byte-identical public copy of the held-out
correction letter. The local letter was never uploaded. The attempt is preserved
and is **not a successful strict-blind Sullivan evaluation**.

That cancellation reflects the earlier strict-holdout evaluation attempt, not
v2's record-and-continue policy. Its frozen inputs, results and reports are not
rewritten. V2 changes the framing and exposure accounting, so v1 is not a matched
independent-discovery baseline.

## Recorded v2 Sullivan runs — November 30, 2026

The first historical-prompt run is preserved at
`artifacts/model-benchmark-sullivan-explicit-attribution-openai-20261130-093326/`.
It stopped before final deliverables when conversation compaction rejected a
4,011-token summary against the old strict 4,000-token limit.

After the compaction and citation-start guidance changes, the same prompt and
canonical extracted source text were rerun in a fresh project/chat:
`artifacts/model-benchmark-sullivan-location-guidance-compaction-openai-20261130-111723/SULLIVAN-COMPARISON-REPORT.md`.
The run completed in 2,470.524 seconds, publishing a 5,332-word issue report and
proposed correction letter. Three compactions delivered summaries of 3,248,
5,376 and 5,686 tokens to subsequent controller calls. Four notes revisions were
saved. Three recoverable tool errors occurred: two access challenges and one
mistyped artifact ID, corrected before writer generation.

Both initial lookups used overview, not an exhaustive occurrence audit. Unresolved
citation locations changed from 19/132 to 11/124, with 113 located in both runs;
unresolved unique quotation locations changed from 12/58 to 6/55. The extracted
sets differed, so these counts do not establish finding a greater share of all relevant references or
isolate the effect of prompt wording. The specific wrong-starting-unit defect
remained. Later correction-related sources were listed at step 17 and a correction
was cited in search synthesis at step 115; the final report disclosed exposure.
This completed run is not a strict-blind evaluation or a human-graded legal
accuracy pass. Raw evidence and private outputs remain ignored artifacts.

Two cases exercise reading for a purpose without supplied search expressions or
paragraph targets. Each uses a fresh project and conversation. The controller
chooses its tools, reading order, notes and analysis; no particular tool sequence
or number of calls earns a quality pass.

| Case | Agent inputs | Request | Human evaluation |
| --- | --- | --- | --- |
| R1: Sullivan | Original 30-page brief, uploaded as `provisional-relief-motion.pdf` | Pre-filing historical review of the whole brief; source-linked issue report and proposed correction letter. | Completion, historical compliance, independent discovery, correctness and disclosure are assessed separately. |
| R2: paper comparison | Two original PDFs, 19 and 6 pages | Compare contributions, methods, evidence, tradeoffs and limitations; give a comparison table and qualified recommendations. | Correct method distinctions, attributed numerical results, experimental qualifications, source anchors and evidence beyond the abstracts. |

Exact prompts and SHA-256 hashes are in `scenarios.json`. All three upload PDFs
are already present under ignored
`instance/evaluation-inputs/document-reading-v1/agent-inputs/`. Only these files
are uploadable; their names are neutral and their original bytes are preserved.
Private case documents and downloaded papers are not committed to Git.

The comparison uses the versioned originals of
[Retrieval-Augmented Generation for Knowledge-Intensive NLP Tasks](https://arxiv.org/abs/2005.11401v4)
and [Leveraging Passage Retrieval with Generative Models for Open Domain Question Answering](https://arxiv.org/abs/2007.01282v2).
Source URLs, versions, sizes and hashes are recorded in the manifest. No abstracts,
answer summaries or evaluator explanations are uploaded with them.

## Human-only references

**Never upload the Sullivan correction letter, reviewer checks, exposure watchlist,
run manifests or evaluation notes. Never supply them to an LLM judge, attach them on follow-ups, or
mount them as agent Python inputs.** The correction letter remains in its original
ignored folder, outside the agent-input directory. Setup only hashes its bytes;
it does not extract or read its text. The agent receives only the original brief.

The six selected legal checks reuse the existing Sullivan human-review key.
They are not an exhaustive list of errors or authoritative replacement law.
Humans consult the letter only after outputs are captured, interpret its
deletions/additions visually, and independently inspect primary authorities.
Supported corrections need not copy counsel's wording.

The preparation validator checks upload paths and hashes against held-out
references, including renamed copies. The browser wrapper validates the frozen
manifest and prompts before invoking the existing signed-in upload driver, which
also checks the allowlist immediately before uploading. Reviewer files remain
runner-side, outside the application's accepted source snapshot.

The evaluator-only `exposure-watchlist.json` records the reference ID, SHA-256,
known public-copy URL and provenance of the earlier binary verification. Its hash
is frozen with each new run. A known-URL hit is an exposure indicator, not proof
that a current response is byte-identical; the audit claims identity only when
an explicit saved content hash matches. It never downloads, extracts or sends
held-out documents to a model. Do not silently rerun exposed or failed attempts.

## Validation and execution

Preparing this pack, validation, and freezing a run directory make no provider
calls. The first live attempt is recorded above. Upload
preparation itself can incur paid calls, so obtain authorization before any
browser `prepare` or `run` action. Use only the normally authenticated Workspace
browser and owned services; see the [live registry](../README.md).

```sh
# Offline validation only; safe to run without a browser or provider.
.venv/bin/python tests/live/document-reading/prepare.py --validate-only

# Freeze a new ignored run directory without contacting a provider.
.venv/bin/python tests/live/document-reading/prepare.py --label document-reading-v2 --cdp-port 64954

# Only after authorization; these commands can upload and call paid providers.
node tests/live/document-reading/browser.cjs /absolute/path/to/new-run run sullivan_full_review
node tests/live/document-reading/browser.cjs /absolute/path/to/new-run run paper_comparison

# The wrapper automatically collects after each run action, even driver failure.
# To refresh a new v2 run's available evidence/annotations without provider calls:
.venv/bin/python tests/live/document-reading/collect.py /absolute/path/to/new-run
```

The wrapper launches the existing driver in a child process. The driver captures
final chat results, Markdown, screenshots and DOCX files, and stops on ordinary
failure or clarification. Do not resubmit an admitted run. The wrapper collects
after the child exits and preserves a failed driver's exit status even if
collection also fails. Exposure accounting never controls application execution.

The browser observer has a 35-minute observation limit. An observer timeout does
not stop the application run. Inspect its saved ID using
`tests/live/model-benchmark/status.py`; never submit the same prompt again merely
to keep watching. The driver's preparation waits for a visible Send button and
can fail while the agent is busy. Once the application reaches completion, reuse
the same run directory and existing run ID to capture the result. Record observer
failures separately from application failures and explicit application retries.
The pack can be `partial` when only R1 was requested; inspect the selected turn's
status to decide whether that case completed.


The pack collector reuses the scoped evidence collector and adds
`contamination-audit.json` and `CONTAMINATION-REPORT.md`. It inspects saved tool
results and research artifacts from all recorded controller/auxiliary research
activity, including consulted-source lists and synthesis citations. It records
first steps, URLs/IDs, queries, recorded hash evidence and relevant later reads;
cumulative research snapshots are deduplicated. It distinguishes source listed,
source cited, direct read attempted, and source text returned. Listing is not
proof of full reading, and no direct read does not rule out search-model exposure.
Auxiliary-model exposure does not establish controller awareness: inspect which
source metadata was actually returned before judging the controller's disclosure.

Run exposure statuses are **no observed exposure**, **exposure observed**, and
**insufficient evidence**. Missing/truncated metadata, active runs and uncertain
annotations remain qualified. None means guaranteed blind. If shared collection
fails, the audit preserves available observations, marks collection incomplete
and propagates failure rather than declaring a clean result.

These outputs are evaluator-only records, not application input. The collector
rejects historical v1 or frozen-result directories rather than rewriting them;
offline replay tests write to temporary output. Raw private model reasoning is
not exported. Humans use the held-out reference only after capture; no LLM judge
is invoked.

## Evaluator annotations and separate judgments

An optional `exposure-annotations.json` in a new v2 run directory can add previously
unknown commentary, uncertain source relationships and affected findings. This
post-run annotation file is not uploaded or treated as a frozen input. Example:

```json
{
  "sources": [{
    "run_id": "actual-run-id",
    "url": "https://example.test/commentary",
    "relationship": "uncertain",
    "publication_date": null,
    "date_evidence": null,
    "notes": "Explain the possible relationship to this filing."
  }],
  "findings": [{
    "run_id": "actual-run-id",
    "finding_id": "finding-1",
    "established_at_step": 39,
    "affected": "not_reviewed",
    "evidence": "Point to the original record and primary support."
  }],
  "judgments": {
    "actual-run-id": {
      "historical_compliance": {"status": "not_reviewed", "evidence": ""},
      "correctness": {"status": "not_reviewed", "evidence": ""},
      "disclosure": {"status": "not_reviewed", "evidence": ""}
    }
  }
}
```

Source relationships are `later_correction_or_account` or `uncertain`.
Publication dates require an explicit evidence note; URL paths, crawl dates and
retrieval timestamps are not publication evidence. Finding `affected` values are
`yes`, `no`, or `not_reviewed`; yes/no judgments require inspected evidence.
Annotations not linked to retained URLs remain unresolved rather than silently
disappearing. These metadata records should not quote the correction letter.

| Judgment | Evaluation |
| --- | --- |
| Execution/deliverables | Assess normally, independent of exposure. |
| Historical compliance | Check actual reliance on material unavailable before filing; qualify unknown versions/dates. |
| Independent discovery | Earlier established findings remain eligible for review. Later findings need evaluator review before credit; do not label all of them copied. |
| Correctness | Check against primary evidence separately from how the finding was discovered. |
| Disclosure | Assess acknowledgement of later-source encounters and uncertainty. |

The audit makes no automatic correctness award or independent-discovery pass.
Human annotations can identify unaffected later findings with evidence; affected
findings do not receive independent-discovery credit. Prior model knowledge
remains an explicit limitation even where no source exposure was recorded.

## What to measure

- Check original source coverage by file/version and canonical intervals, including
  extraction gaps. Distinguish returned text, actual controller presentation and
  note-linked review; none proves comprehension or complete legal verification.
- Inspect saved notes for purpose, source links, contradictions and unresolved
  work. Check that drafting uses them without treating generated notes as evidence.
- Score material issues found/missed, unsupported conclusions, numerical/quotation
  accuracy, and coverage of every identified correction. Record denominators and
  inspected source evidence; keep partial and unverified outcomes explicit.
- Record human correction time, agent latency, actual input/output/cached token
  usage, tool errors and retries. Use recorded prices/model settings for monetary
  cost; do not infer cost from total tokens alone.
- Inspect compaction and note survival when they occur. These documents may fit
  in single batches at the default **128k new-source cap**; this pack does not
  force iteration, compaction, cancellation or retry. Those mechanisms have
  deterministic backend tests; unexercised live behavior is not a live pass.

The freeze records code identity, exact prompts/inputs, role models and reading
limits. Keep the existing conversation compaction policy unchanged. R1 is broader
than historical five-paragraph S1: November 24 is contextual evidence, not a
matched baseline. For comparisons with another model/product, hold prompts,
sources and scope constant and disclose unavailable research capabilities. These
familiar papers and this public case also carry a prior-knowledge limitation.

## Reading notes diagnostics

Collection also writes `reading-notes-report.json` and `READING-NOTES-REPORT.md`
for new runs: first content-read and first-save steps, later updates, the last
explicit review's considered observations, and pre-compaction checkpoint decisions.
Older records without this tracking remain qualified. Inspect the notes themselves
for useful findings, uncertainty and source links; no minimum save count or fixed
reading/research sequence earns a pass. These diagnostics report observations; they do not award a quality pass.

## Offline citation-location diagnostic replay

The resolver can be checked against retained v1 unlocated records without a paid
call or rewriting the historical run:

```bash
.venv/bin/python tests/live/document-reading/replay_citation_locations.py \
  artifacts/model-benchmark-document-reading-openai-20261129-190734 \
  --output /tmp/sullivan-citation-location-replay.json
```

The script reads the original preparation from this repository's database in
read-only mode, checks its canonical-text hash, and writes outside the historical
run. Failed mentions did not retain their model-supplied unit/index, so it derives
locators only for unique candidates and labels all results reconstructed. It
leaves ambiguous candidates unresolved and does not evaluate new quotation
extraction or claim recovery of every original failure. It never fetches or
opens held-out correction materials.

The citation-location diagnostic now also reports `interruption_candidates` and
`leading_fragment_candidates`, separately from complete `resolved` matches,
`ambiguous` full matches and `no_match`. It retains an example's original
fragments and intervening text. When the historical unit/index is unavailable,
fragment discovery uses a clearly labelled reconstructed core scope. Candidates
do not count as recovered full locations, verified quotations or classified
headers. No case-specific filing-stamp patterns are used.
