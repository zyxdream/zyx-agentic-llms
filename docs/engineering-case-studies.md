# Engineering case studies

Interview preparation and a living record of improvements to Workspace. Each
entry starts with a short spoken answer, then records Problem → Action → Result,
technical decisions, AI-assisted development, and evidence.

First-person answers describe work I directed and developed with an AI coding
assistant. They do not imply that I personally wrote every line. Measurements
are scoped to the recorded experiments, not production-wide guarantees.

- [Prompt organization and experimental evaluation](#1-prompt-organization-and-experimental-evaluation)
- [Traceable document retrieval and extraction](#2-traceable-document-retrieval-and-extraction)
- [Template for future entries](#template-for-future-entries)

## 1. Prompt organization and experimental evaluation

Recorded: November 26–27, 2026. Useful for questions about performance,
experimentation, agent architecture, and changing a decision after new evidence.

### Short interview answer

> I reorganized an agent's context so that project information, conversation
> memory, recent turns, the current assignment, and working state were easier to
> distinguish. Instead of assuming that a cleaner prompt would perform better,
> I compared the old layout, the new layout without project context, and the new
> layout with project context. Across three repetitions of a three-turn Excel
> workflow per arm, the layout-only arm used 17.5% fewer input tokens and 16.4%
> less wall time than baseline. It passed all 27 deterministic quality checks
> with zero tool errors. The added project-context arm did not outperform
> layout-only, even though the first smoke run suggested it would. I used an AI
> coding assistant for implementation and evaluation tooling, while checking
> actual provider traces and keeping the claims limited to the experiment. The
> important outcome was both a measured improvement and evidence to reject a
> more complicated approach for this workload.

### Problem → Action → Result

**Problem.** The previous context format combined several purposes in one JSON
message and duplicated some conversation material. Early comparisons also mixed
layout changes with extra project information, different tool choices, and
cold/warm cache conditions. A faster run alone could not identify the cause.

**Action.** I separated the context into explicit messages, then used a three-arm
benchmark to distinguish message organization from added project context. I
examined provider requests and usage alongside durable run records, checked tool
errors and output requirements, and expanded the smoke run to three repetitions
rather than selecting its most favorable result.

**Result.** All **27 turns completed across the experiment**, with nine turns per
arm. Layout-only reduced aggregate input by **200,920 tokens** and summed wall
time by **145.0 seconds** versus baseline. The project-context arm used more
input and wall time than layout-only. I treated that negative result as a design
constraint rather than claiming that more context was automatically better.

### Technical deep dive

#### What changed

The old layout placed assignment, conversation, documents and draft information
inside one JSON context message. The revised layout separated project context,
session memory, recent turns, the current assignment, and current state. It also
reduced duplicated conversation content. Working state remained data rather
than an additional source of system-level instructions.

Separating these responsibilities made the assembled input inspectable. It did
not by itself establish faster execution, better caching, or better answers;
those were separate measurement questions.

#### How the comparison worked

| Arm | Message layout | Added project context | Purpose |
| --- | --- | --- | --- |
| Baseline | Previous single-JSON layout | Off | Reference behavior |
| Layout | Revised session-memory layout | Off | Examine organization separately |
| Project | Revised session-memory layout | On | Examine the additional project context |

Each arm had three conversations, each running E1 review, E2 recalculation, and
E3 variance explanation. That is **3 arms × 3 repetitions × 3 turns = 27 turns**.
Project documents were uploaded once per arm and reused across its repetitions.
This was an Excel E1–E3 workflow comparison, not a universal legal-agent test or
27 repetitions of one request.

The collector recorded token categories, provider-call duration, run wall time,
tool activity and deterministic quality checks. Provider time and wall time were
kept distinct. Unexpected or unassigned captured calls required inspection rather
than being silently attributed to an arm.

#### Verified results

These are arm totals across nine turns each. Wall time is the sum of run times,
not the latency of one request. Input tokens include repeated context across
provider calls, not unique source text.

| Metric | Baseline | Layout | Project |
| --- | ---: | ---: | ---: |
| Provider calls | 83 | 72 | 74 |
| Input tokens | 1,150,709 | 949,789 | 981,793 |
| Output tokens | 50,261 | 42,201 | 47,249 |
| Cached-input ratio | 69.2% | 69.3% | 70.6% |
| Summed provider time | 833.0 s | 695.3 s | 762.2 s |
| Summed run wall time | 882.2 s | 737.2 s | 803.5 s |
| Tool errors | 2 | 0 | 1 |
| Deterministic quality checks | 26/27 | 27/27 | 27/27 |

From the aggregate totals, layout versus baseline used **17.5% fewer input
tokens**, **16.0% fewer output tokens**, and **16.4% less wall time**. It also made
11 fewer provider calls. Input and wall-time totals were lower in each of the
three layout repetitions, although the third repetition had a substantially
larger difference.

Project versus layout used **3.4% more input tokens** and **9.0% more wall time**.
That does not establish that project summaries are generally unhelpful. It means
this additional context did not improve these recorded totals for this workload.

**Turns and checks are different denominators.** Each repetition had two E1
checks, three E2 checks, and four E3 checks. Three repetitions therefore produced
27 checks per arm. The layout arm passed 27/27 checks over nine turns; it did not
run 27 turns by itself. The checks covered such requirements as formula/payment
review, output files, revised totals, variance, and prior-workbook handling.
They were not a blinded assessment of every statement's correctness.

#### Decisions and limits

The smoke run favored added project context; the complete repetitions reversed
that conclusion. I used the fuller evidence as the result and retained the smoke
run as the pilot. I did not use either as proof of statistical significance.

Cache ratios were broadly similar, so I did not attribute the improvement to
increased cache hits. Exact monetary savings were not calculated because the
record did not include a provider price table. Three repetitions and one Excel
workflow do not establish a universal speedup, production savings, or benefits
across legal workloads. More repetitions, order/cache controls, additional tasks
and blinded semantic review would strengthen the evaluation.

### How AI coding helped

I used an AI coding assistant to work through the context assembly, implement
changes, and develop the capture and comparison tooling. The valuable use of AI
was the feedback loop between repository inspection, code, real execution and
measured evidence—not simply asking it to rewrite a prompt.

My role was to define the comparison, challenge the smoke-only conclusion,
request complete results, and insist that quality, cache behavior and latency
remain separate claims. The implementation and collector are reviewable; the
assistant's explanation alone was not the evidence.

### Likely interview follow-ups

**How did you separate the effects?** The layout arm omitted added project
context, while the project arm enabled it. This gave a more informative
comparison than changing both at once, though a small experiment still has
variance and shared cache conditions to consider.

**Why not report cost savings?** Token categories are available, but billing
requires the appropriate per-model rates and cached-input treatment. Fewer tokens
are an efficiency result; they are not an exact dollar amount.

**What did you learn from the unsuccessful arm?** More context can add work
without improving decisions. I would investigate relevance and selection before
making it a default, rather than defending the original hypothesis.

**What would you do next?** Increase repetitions, balance execution order, add
blinded quality review, and repeat on other workflows. Inspect per-turn and paired
differences rather than relying only on arm totals.

### Evidence

Tracked, available in a normal checkout:

- [Benchmark design and operation](../tests/live/prompt-layout/README.md)
- [Benchmark collector](../tests/live/prompt-layout/collect.py)
- [Agent harness documentation](agent-harness.md)
- Implementation history: `7a12185` (compact conversation/document context),
  `c8cc20e` (context organization), `b1d398f` (paired benchmark), and `fb2924d`
  (benchmark record). These identify history, not a guarantee that raw results
  are included in the Git tree.

Local evidence, intentionally ignored and unavailable in a normal Git checkout:

- `artifacts/prompt-comparison-20261126/FULL-RESULTS.md`
- `artifacts/prompt-comparison-20261126/README.md` — earlier observations and
  interview discussion; use the full results above rather than smoke-only totals.
- `artifacts/prompt-layout-prompt-layout-smoke-20261127-002707/report-full/README.md`
  and its companion CSV files. Despite the directory name, `report-full` contains
  the three-repetition results.

## 2. Traceable document retrieval and extraction

Recorded: November 28, 2026. Useful for questions about debugging AI systems,
reliability, tool contracts, working with generated code, and engineering judgment.

### Short interview answer

> I investigated an agent that needed to review five specific document
> paragraphs. The difficulty was that extracted text and indexed document
> locations were being treated as if they were the same capability. I introduced
> structured retrieval requests, explicit location capabilities, and outcomes
> that distinguish an unresolved location from an unsuccessful search. I then
> captured the actual tool arguments, results, and next model inputs to verify
> the handoff. In a bounded repeat, all five requested passages were read and
> all three completed tool observations reached the next model call unchanged.
> The full backend suite passed 1,066 tests. The AI coding assistant helped with
> implementation, tests, and tracing, but I also inspected the extraction code
> generated by the running agent. Some instructions were followed inconsistently,
> so I kept safeguards explicitly advisory and did not claim that passing this
> positive case proved general extraction reliability.

### Problem → Action → Result

**Problem.** Earlier search requests mixed paragraph numbers with topical words.
Lexical search could match those numbers in headers and citations. A PDF could
have complete extracted text but no native numbered-paragraph index. Meanwhile,
a successful tool call could still leave the requested information unavailable.
It was necessary to determine whether the failure was retrieval, missing source
structure, tool-result delivery, or later authority identification.

**Action.** I improved request structure, exposed what each accepted preparation
could actually resolve, and preserved original source coordinates. I asked for
exact provider-input captures instead of relying on final answers or log summaries.
The controller could use search, reading, or generated Python as appropriate;
there was no mandatory retry sequence. I also strengthened query and extraction
guidance after examining actual generated code.

**Result.** In the final bounded repeat, all five requested paragraph intervals
were source-exact and covered by the subsequent original-range read. All **3/3
completed tool observations followed by another controller call** arrived there
byte-for-byte. The full offline backend suite passed **1,066 tests, with 20
skipped**. That is the total suite result, not the number of tests added for this
change. Source delivery was verified; a completed legal audit was not.

### Technical deep dive

#### Locate the failure before changing the workflow

I separated five facts: the tool executed, the location resolved, matching
evidence was found, the evidence was delivered, and the requested review was
completed. None automatically proves the next.

For example, an unresolved PDF paragraph label is not evidence that the paragraph
is absent. Similarly, later citation-identification failures do not prove that
`read_sources` omitted the paragraph. Reading an external authority also does
not repair an unsuccessful mapping of a citation to its original occurrence.

#### Make source capabilities explicit

Document cards expose which saved structures support physical pages, encoded
page labels, numbered paragraphs, headings, blocks and native tables. Availability
is tied to the accepted preparation version and is separate from text-extraction
coverage. Historical preparations can be inspected without rewriting their saved
records. An available index does not guarantee that a particular label is unique.

Structured requests separate information needs, alternative expressions, phrases
and locations. Restrictions do not silently widen when resolution fails. The
LLM supplies intent; Python calculates original-text positions. Those offsets
are zero-based character positions with an exclusive end, not byte positions or
numbers guessed by the model.

The retrieval design also preserves match attribution, bounded delivery and
stable continuation. Multiple requests can refer to shared excerpts without
repeating their text or claiming they matched every sentence in the excerpt.

#### Inspect the controller's generated code

In the live opening, the controller—not another model inside the search
tool—generated the Python extraction code. It had access to full canonical text,
not just the returned search snippets.

Early code selected the first matching label, skipped missing labels, and could
read to the document's end when the expected next label was absent. Guidance
was extended to cover duplicate candidates, explicit missing-target outcomes,
uncertain boundaries, bounded previews and preservation of UTF-8 text and line
endings. CRLF translation matters because changing line endings changes offsets.

A later repeat returned an entry for each requested target, collected all matching
labels, used `newline=''`, and returned a flag indicating whether the next label
was found. A missing label would appear as an empty match list. Those are observed
properties of that script, not proof that every future model decision will comply.
The positive-case PDF did not exercise missing or duplicate labels. Finding the
next numeric label also does not independently establish semantic paragraph
identity; a range can include a following heading or page header.

The chosen scope was guidance and tests, not a new runtime validator or universal
paragraph regex. Original text, authorization and version checks remained the
basis for subsequent source reads.

#### Validate the handoff and distinguish evidence from inference

I compared saved tool-result strings with the immediate next provider request,
including the original function-call reference. This ruled out a missing or
summarized-away observation for the checked steps. It did not prove that the model
interpreted the observation correctly.

The final repeat's first operation inspected two PDF pages as hints, then used
Python to locate all five targets and read four source ranges. The read returned
5,750 characters. This is a delivery measurement, not a quality score. Other
openings returned different amounts of surrounding context.

One earlier capability-aware opening increased the first four controller input
counts from 46,704 to 68,028 because numeric queries returned noisy evidence.
That counterexample is why I did not present the retrieval work as an efficiency
win. Ordinary noise is acceptable when the agent can recover; excessive noise,
missing information and false completeness require different responses.

The bounded repeat was intentionally stopped after source reading and the next
controller decision. It therefore could not establish final authority coverage,
final-output quality, or whether unresolved findings would eventually be handled
correctly. Separate mocked-controller tests verified delivery of uncertain
outcomes and Unicode/CRLF offsets, not model intelligence or generated-code safety.

### How AI coding helped

I used the coding assistant to inspect the implementation, change tool contracts,
write regression checks, capture real provider traffic, and compare actual
requests and results. I also used it to inspect code generated by the application
controller. These were distinct roles: the coding assistant changed the harness;
the runtime controller chose tools and generated extraction code during evaluation.

My decisions were to preserve source meaning, avoid a rigid retrieval workflow,
keep Python available, and require concrete evidence before accepting a claimed
fix. Repeated live openings exposed inconsistent behavior that a single polished
example would have hidden. I kept those limitations in the result rather than
reporting the assistant's proposed safeguards as guaranteed behavior.

### Likely interview follow-ups

**Why not force every request through exact matching?** Topic questions need
lexical alternatives, while labels and quotations may benefit from phrase
matching. Direct reading or Python inspection can be more appropriate. A fixed
sequence adds work without necessarily addressing the actual gap.

**Did the code solve arbitrary paragraph extraction?** No. The observed labels
were unique and the expected next labels existed. General documents can contain
repeated headings, different numbering and unclear boundaries. The runtime did
not acquire a semantic paragraph validator.

**What did the passing tests establish?** Regression behavior, source/version
handling and data flow. Model doubles can preserve a missing-target outcome but
cannot show that a real model will generate it. The live trace supplied separate,
limited behavioral evidence.

**Why allow any noise?** Clean retrieval is not an end in itself. I would judge
whether the requested evidence is present, whether the controller recognizes gaps,
and how much context and time recovery consumes. A completed search is not proof
of complete reading, and no fixed noise percentage answers that question.

**What remains?** Broader document evaluations, negative-case model tests and
separate work on citation-identification failures. Changes to ranking, full-read
orchestration or runtime validation need their own evidence and scope decisions.

### Evidence

Tracked, available in a normal checkout:

- [Source capabilities and follow-up guidance](agent-harness.md#source-location-capabilities-and-follow-up-decisions)
- [Scoped retrieval implementation](../backend/util/scoped_retrieval.py)
- [Source capability implementation](../backend/util/source_capabilities.py)
- [Capability regression checks](../tests/test_source_capabilities.py)
- [Extraction follow-up/data-flow checks](../tests/test_locator_followup.py)
- Implementation history: `170c4a8` (source structure), `5814f4e` (structured
  retrieval), `f1e396a` (capabilities and follow-up guidance).

Local evidence, intentionally ignored and unavailable in a normal Git checkout:

- `artifacts/step-traces/20261128-221611-scoped-retrieval-s1/COMPARISON.md`
- `artifacts/step-traces/20261128-224916-location-followup-s1/REPORT.md`
- `artifacts/step-traces/20261128-232402-locator-extraction-s1/REPORT.md`
- `artifacts/step-traces/20261128-232402-locator-extraction-s1/offline-suite.log`
- `artifacts/step-traces/20261128-233559-locator-repeat-s1/REPORT.md` and
  `source-coverage-check.json` in the same directory.

The raw traces and source materials remain local. The aggregate results and
technical explanation above are the shareable record; the evidence paths do not
promise that the raw files are published with this repository.

## Template for future entries

### Title, date and interview theme

Name the concrete problem or improvement. Identify whether the work is proposed,
implemented, tested offline, evaluated live, or deployed; do not conflate them.

### Short interview answer

Write one spoken paragraph: problem, my decisions and actions, measured result,
and one useful lesson. Distinguish AI-assisted implementation from my own role.

### Problem → Action → Result

- **Problem:** actual versus expected behavior, impact and initial uncertainty.
- **Action:** investigation, alternatives, decisions and implementation.
- **Result:** verified outcome, baseline, denominator and limits. If a hypothesis
  failed or no improvement was measured, say so.

### Technical deep dive

Explain root cause, architecture or interface changes, tradeoffs, failure modes,
validation design and remaining work. Separate measured facts from explanations
that remain hypotheses.

### How AI coding helped

Record specific assistant tasks, how I checked its output, what I rejected or
corrected, and which decisions I owned. Do not invent development-time savings.

### Likely interview follow-ups

Prepare answers about alternatives, measurement validity, failures, operational
constraints and the next experiment.

### Evidence

List tracked code/docs, relevant commits and dated measurement sources. Mark
ignored reports as local-only. Keep enough aggregate context in this document
for a reader without those files; exclude private source content and credentials.
