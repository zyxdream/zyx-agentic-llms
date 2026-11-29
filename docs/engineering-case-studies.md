# Engineering case studies

Interview preparation and a living record of improvements to Workspace. Each
entry includes a short spoken answer, Problem → Action → Result, how AI coding
helped, and a brief record of unresolved issues or next steps.

First-person answers describe work I directed and developed with an AI coding
assistant. Quantified results come from recorded case benchmarks and live evaluations.
Engineering decisions are also supported by code review, traces and the
investigation workflow; they are not production-wide guarantees. Raw logs and private source documents
remain local.

- [Prompt organization and experimental evaluation](#1-prompt-organization-and-experimental-evaluation)
- [Traceable document retrieval and extraction](#2-traceable-document-retrieval-and-extraction)
- [Agent engineering interview notes](#agent-engineering-interview-notes)
- [Template for future entries](#template-for-future-entries)

## 1. Prompt organization and experimental evaluation

Recorded: November 26–27, 2026.

### Short interview answer

> I reorganized an agent's context so project information, conversation memory,
> recent turns and the current assignment were easier to distinguish. I then
> benchmarked the old layout, the new layout, and the new layout with added
> project context. Across three repetitions of a three-turn Excel workflow per
> arm, layout-only used 17.5% fewer input tokens and 16.4% less wall time than
> baseline, while improving task checks from 26/27 to 27/27 and reducing tool
> errors from two to zero. The project-context arm did not outperform
> layout-only, reversing the impression from the first smoke run. I used an AI
> coding assistant to implement the changes and automate trace collection, but
> used the full case results to decide what actually improved.

### Problem → Action → Result

**Problem.** The previous prompt combined several kinds of context in one JSON
message and duplicated some conversation material. Early comparisons changed
both layout and project context, making it difficult to tell which change helped.
A favorable single run was insufficient evidence.

**Action.** I separated the context and compared three arms: the old layout,
the revised layout without added project context, and the revised layout with
project context. Each arm ran three conversations containing E1 review, E2
recalculation and E3 variance explanation. I captured actual provider usage,
execution time, tool errors and checks of the requested outputs.

**Result. Layout-only improved measured efficiency and task outcomes in this
benchmark.** Across nine turns per arm:

| Measure | Baseline | Layout-only | Improvement |
| --- | ---: | ---: | --- |
| Input tokens | 1,150,709 | 949,789 | **200,920 fewer; 17.5% reduction** |
| Output tokens | 50,261 | 42,201 | **16.0% reduction** |
| Summed run wall time | 882.2 s | 737.2 s | **145.0 s less; 16.4% reduction** |
| Provider calls | 83 | 72 | **11 fewer calls** |
| Tool errors | 2 | 0 | **No tool errors observed in the layout arm** |
| Task quality checks | 26/27 | 27/27 | **All recorded task checks passed** |

Input and wall-time totals were lower in all three layout repetitions. The
checks covered formula/payment review, requested output files, revised totals,
variance and prior-workbook handling.

The added project-context arm used **981,793 input tokens and 803.5 seconds**:
**3.4% more input and 9.0% more wall time than layout-only**, with one tool error
and 27/27 task checks. This reversed the smoke-run impression that added project
context was the best option. The practical conclusion was to distinguish the
benefit of organization from the cost of additional context.

**Benchmark scope:** 27 completed turns overall, nine per arm. The 27 quality
checks per arm are a separate denominator: each repetition had two E1 checks,
three E2 checks and four E3 checks. Wall time is summed across turns, not the
latency of a single request. Cache ratios were broadly unchanged at 69.2%, 69.3%
and 70.6% for baseline, layout and project respectively.

### How AI coding helped

I used the coding assistant to inspect context assembly, implement the variants,
and automate provider-trace collection and comparison. My role was to define the
comparison, challenge the smoke-only conclusion, and require actual case outcomes
rather than accepting the assistant's explanation as evidence.

### Remaining issues and next steps

- Three repetitions of one Excel workflow do not establish statistical
  significance or a universal improvement. Add repetitions, balance execution
  order/cache conditions, and evaluate other workflows.
- The task checks are not a blinded assessment of every generated statement.
  Add semantic review before making broader quality claims.
- Exact monetary savings were not measured. They require provider rates and
  the correct treatment of cached input.
- Added project context needs further investigation; these results do not show
  that project summaries are generally unhelpful.

### Likely interview follow-ups

**What changed your decision?** The fuller repetitions reversed the smoke-run
conclusion about project context. I retained that negative result instead of
selecting the most favorable run.

**What improved most clearly?** The layout arm reduced token use and summed wall
time while meeting all recorded task checks. I would quote those measured
results, not claim a general cost or accuracy improvement.

### Evidence

Tracked:

- [Benchmark design and operation](../tests/live/prompt-layout/README.md)
- [Benchmark collector](../tests/live/prompt-layout/collect.py)
- Implementation history: `7a12185`, `c8cc20e`, `b1d398f`, `fb2924d`.

Local evidence, ignored and unavailable in a normal Git checkout:

- `artifacts/prompt-comparison-20261126/FULL-RESULTS.md`
- `artifacts/prompt-layout-prompt-layout-smoke-20261127-002707/report-full/README.md`
  and its companion CSV files. Despite the directory name, `report-full` contains
  the three-repetition results, not just the smoke run.

## 2. Traceable document retrieval and extraction

Recorded: November 28, 2026.

### Short interview answer

> I investigated a document agent that needed to review five specific
> paragraphs. Numeric searches returned unrelated headers and citations, while
> complete text extraction did not mean paragraph locations were indexed. I
> introduced structured requests and explicit source capabilities, then used
> live traces to inspect the agent's recovery and verify exactly what reached
> the next model call. In the final bounded repeat, the agent read all five
> requested passages using a 5,750-character source response, compared with
> 30,959 characters in the older run. The generated extraction code also became
> more explicit about multiple matches and uncertain boundaries. The clear
> improvements were more focused source delivery and observable recovery—not
> proven end-to-end speed or legal accuracy. AI coding helped me implement and
> inspect the system, while repeated case runs exposed what still needed work.

### Problem → Action → Result

**Problem.** Earlier searches mixed paragraph numbers with topical words, so
numbers in headers and citations could match. A source could have complete text
but no native paragraph index. Generated extraction code could select the first
match, omit missing targets or assume the document's end was a valid boundary.
A final answer alone did not reveal which stage was responsible.

**Action.** I introduced structured retrieval requests and source-location
capabilities, kept original-text positions traceable, and improved guidance for
search and Python-based recovery. I captured actual tool arguments, results and
next model inputs. The controller remained free to choose search, reading or
Python rather than follow a fixed sequence.

**Result. The live case showed more focused source delivery, successful recovery
for the requested passages, and more explicit extraction outcomes.**

| Aspect | Earlier behavior | Observed improvement |
| --- | --- | --- |
| Source delivery | November 24 first read returned 30,959 characters | Final repeat returned **5,750 characters**, with **all five requested paragraph intervals included** |
| Missing location index | Paragraph requests could not be resolved from the PDF's native metadata | The controller received explicit capability information and recovered through source inspection/Python |
| Generated extraction | Earlier code selected the first match and could omit missing targets | Final script collected all matches and returned an entry for every target; missing labels would appear as an empty list |
| Ending boundary | Earlier code could extend to EOF when the next label was absent | Final script returned a boundary flag and a bounded fallback |
| Source and handoff verification | Final answers alone could not establish what was read or passed onward | **5/5 requested intervals matched the saved source exactly; 3/3 completed tool observations reached the next controller input byte-for-byte** |

The final opening inspected PDF pages as hints, located the target labels with
Python, read four source ranges covering the five paragraphs, and requested
authority lookup. It was then intentionally stopped. Some returned text still
included a following heading or page header.

**Benchmark limits:** the November 24 and final reads used different preparations
and controller paths, so their character counts demonstrate a narrower read,
not an isolated performance comparison. Earlier runs also obtained the requested
text; this is not evidence of a recall improvement from zero to five paragraphs.
One intermediate opening increased the first four controller input counts from
**46,704 to 68,028** because of noisy numeric matches. Smaller source responses
therefore did not establish lower overall token use or faster completion.

### How AI coding helped

I used the coding assistant to inspect tool contracts, implement changes,
automate live captures and compare exact inputs and outputs. I also had it
inspect Python generated by the application's controller. These are distinct
roles: the coding assistant changed the harness; the runtime controller chose
actions during the case evaluation. I directed the investigation and required
observed behavior before accepting claims of improvement.

### Remaining issues and next steps

- **Native paragraph lookup remains unavailable for this PDF.** Recovery worked;
  a general paragraph parser was not added.
- **Numeric queries can still be noisy.** Phrase matching and direct inspection
  remain available choices, not guaranteed model behavior.
- **Generated-code safeguards remain advisory.** Different runs followed them
  inconsistently. The final positive case did not exercise missing or duplicate
  labels. Finding the next number does not prove a semantic paragraph boundary.
- **Authority-identification failures remain a separate issue.** Earlier case
  runs reported unmapped citation occurrences; successful source reading does
  not repair them. The bounded repeat did not evaluate their eventual resolution
  or final legal-review quality.
- **Initial context had an inconsistency in the repeat:** the project-context
  envelope said empty while an accepted document card was present. Investigate
  project-summary readiness and status consistency separately.
- Add live cases with missing targets, repeated labels and uncertain boundaries,
  then run a full review to evaluate recovery and truthful final disclosure.

### Likely interview follow-ups

**Did you solve arbitrary document extraction?** No. I improved capability
awareness, observed recovery and source traceability. The successful repeat had
unique labels and the expected next labels; broader cases remain to be evaluated.

**Why accept any search noise?** The goal is to obtain the requested evidence and
recognize gaps. I would measure recovery quality and its context/time cost rather
than impose a universal noise threshold.

### Evidence

Tracked:

- [Source capabilities and follow-up guidance](agent-harness.md#source-location-capabilities-and-follow-up-decisions)
- [Scoped retrieval implementation](../backend/util/scoped_retrieval.py)
- [Source capability implementation](../backend/util/source_capabilities.py)
- Implementation history: `170c4a8`, `5814f4e`, `f1e396a`.

Local case evidence, ignored and unavailable in a normal Git checkout:

- `artifacts/step-traces/20261128-221611-scoped-retrieval-s1/COMPARISON.md`
- `artifacts/step-traces/20261128-224916-location-followup-s1/REPORT.md`
- `artifacts/step-traces/20261128-232402-locator-extraction-s1/REPORT.md`
- `artifacts/step-traces/20261128-233559-locator-repeat-s1/REPORT.md` and
  `source-coverage-check.json` in the same directory.

## Agent engineering interview notes

These are broader engineering capabilities demonstrated by the work above, not
additional benchmark wins or a claim to have covered every job requirement.

| Area | What to explain in an interview |
| --- | --- |
| Evaluation design | Separate task completion, answer quality, retrieval coverage, tool errors, latency and token use. Compare alternatives on the same workload, repeat runs, inspect failures, and retain negative results. The project-context arm reversing its smoke-run result is a concrete example. |
| Debugging agent failures | Reconstruct the actual sequence: assignment → model arguments → tool execution → result → next model input. Compare actual and expected behavior at each boundary. Byte-for-byte handoff checks distinguish missing observations from poor model interpretation. |
| Finding the right root cause | Distinguish a missing location index, weak query, incomplete excerpt, failed citation mapping and incorrect completion claim. Fix the responsible layer instead of repeatedly changing the prompt for every symptom. |
| Tool and controller design | Keep authorization and argument validation deterministic; let the controller choose useful next actions. Use structured inputs, explicit failure outcomes and continuation rather than a fixed search/read/retry pipeline. Explain why guidance is not runtime enforcement. |
| Retrieval and evidence | Preserve original text, source versions and positions. Distinguish lexical relevance, phrase occurrence, location identity and substantive support. Smaller excerpts and more search hits are not automatically better evidence. |
| Context and efficiency | Separate stable instructions, memory, recent turns and current state. Measure whole-run work as well as first-call size; more context, better cache ratios or fewer source characters do not guarantee lower cost. |
| Supervising AI-generated code | Inspect assumptions and error paths, not just successful execution. Check duplicate/missing targets, uncertain boundaries and offset preservation. Distinguish the coding assistant implementing the harness from the application controller generating code at runtime. |
| Operational reliability | Preserve accepted source scope, version checks, durable SQL state, lease fencing and cancellation while changing behavior. Bounded evaluations and restoration of owned services demonstrate controlled experimentation, not production-scale deployment experience. |

**Short debugging answer:** “I first identify whether the failure is in the
model's decision, the tool contract, source access, execution, or the next input.
I inspect actual payloads and original evidence, formulate a specific hypothesis,
and rerun the relevant case. I report what the trace proves and keep remaining
uncertainty explicit.”

**Still to develop or demonstrate:** broader task and document coverage, blinded
semantic evaluation, adversarial-document evaluations, and production monitoring.
Do not present these as completed capabilities merely because the design allows
for them.

## Template for future entries

### Title and date

Name the concrete problem, decision or improvement, and the evidence used to
assess it: a case benchmark, diagnostic trace, design comparison or code review.

### Short interview answer

One spoken paragraph: problem, my actions and decisions, what improved in the
case or investigation, and one useful lesson. Identify the role of AI coding honestly.

### Problem → Action → Result

- **Problem:** actual versus expected behavior and why it mattered.
- **Action:** investigation, decisions and implementation, without a technical
  deep dive.
- **Result:** what improved or became understood. Use before/after case
  measurements when available; otherwise state the supported engineering outcome
  without inventing a number. Keep scope, unsuccessful hypotheses and remaining
  uncertainty visible.

### Engineering judgment and AI coding

Identify the evaluation, debugging, design or reliability skills involved.
Describe specific assistant tasks, how I checked its output, and which decisions
I owned. Do not invent development-time savings.

### Remaining issues and next steps

Briefly record important unresolved logic defects, unverified behavior and the
next case evaluation needed. Distinguish a proposed improvement from a verified fix.

### Likely interview follow-ups

Prepare concise answers about alternatives, measurement validity and limitations.

### Evidence

List case-benchmark reports, tracked code/docs and relevant commits. Mark ignored
reports as local-only. Exclude private source content and credentials.
