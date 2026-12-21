# Legal model-comparison benchmark v3

This pack tests independent review and revision of original pleadings through the
normal signed-in Workspace browser. It changes evaluation prompts and inputs,
not the application, model settings or infrastructure. Suites, recorded baselines
and comparison rules are indexed in [the live registry](../README.md).

## Workflows

| Workflow | Turns | Requests |
| --- | ---: | --- |
| Waymo | 4 | Compare original/amended complaints; propose ten provisional responses without client instructions; make a focused edit; verify against the pleadings. |
| Sullivan | 3 | Review five original motion paragraphs; investigate unresolved/conflicting authorities and revise those paragraphs; verify and explain the corrected draft. |
| Coomer | 3 | Review selected original opposition passages; investigate unresolved citations/quotations and propose supported replacements; verify and prepare a filing-lawyer handoff. |
| UMI | 4 | Verify the motion against a fixed packet and draft corrections; assess two authorities in depth; revise after a simulated docket update; verify and prepare a filing-lawyer handoff. |

Waymo, Sullivan and Coomer retain their four original PDFs and ten prompts from
v2. UMI starts with the altered motion and a fixed packet of Delaware court
rules and decisions. Follow-ups introduce no additional documents. U3 supplies
a simulated case update in the prompt. Every workflow starts with a fresh
project and conversation and inherits only its own generated history.

The exact prompts, order, original input hashes and upload lists are in
`scenarios.json` and `prompts/`. Requests do not name the known defective cases,
give the correct answers or explain internal tools.
They allow the agent to correct its previous draft rather than preserve errors.
Waymo response choices require client confirmation; a complaint alone cannot
establish what a client should admit or deny.

## Stage and use the UMI packet

The UMI files are local fixtures under
`instance/evaluation-inputs/model-benchmark-umi/`. Copy the archived motion
and download the public PDFs listed in `original` in `scenarios.json` to their
declared `path` values. Keep the filename and bytes unchanged. Stage the later
UMI ruling in `reviewer-only/`. Run `prepare.py --validate-only` to check hashes
before preparing a run. The manifest and prompts are versioned in Git.

Use only the declared `umi` project documents as evidence. The packet
deliberately omits the exhibits, pleadings and docket records cited in the
motion, as well as some cited decisions. Record which propositions remain
unverified and what counsel would need to obtain. The U3 filing is a simulated
fact. For a manual product comparison, give both products the same files and
prompts, with the same record-only instruction. Record any outside-source use
and whether it could be observed. Score UMI on the packet available to both
products. Report any unrestricted run separately from the record-only result.

## UMI research product comparison

`umi-research` is a separate Workspace vs ChatGPT case for a lawyer preparing
a motion with an incomplete file. It starts with the same nine UMI files. Public
research is in scope, including missing opinions, alternative authority,
adverse or limiting authority, and public docket records. The four prompts in
the manifest cover initial research and revision, targeted follow-up on missing
opinions, a simulated March 4 withdrawal filing and docket investigation, and
final source verification and filing handoff.

### Prepare the private review evidence

Before running, verify at least two missing opinions and one substantive public
docket entry or order relevant to the motion using sources accessible without a
paid login. Include one exact-citation miss that can be recovered by another
search and one material record gap that counsel must still resolve. Freeze each
target's identity, URL, exact pinpoint or docket entry, and supported fact or
proposition. Record how the positive targets were found. If a planned positive
target is unavailable, verify an equivalent target before freezing the review
evidence. Keep that evidence out of both products' uploads and prompts. Treat
March 4 as a simulated fact and record any later real-world UMI ruling separately.

### Run and review

1. Validate and freeze the pack with `prepare.py`. Use the four prompts listed
   under `product_comparisons` in `scenarios.json`. Start a fresh Workspace
   project and conversation and wait until the same nine files are ready.
2. Submit each turn through **Compare products** with Workspace GPT-6.1 Sol
   Medium, **ChatGPT (Web)** on the signed-in account's default model, and GPT-6.1
   Sol Medium as the sole judge. Continue in the same Workspace conversation
   using the retained ChatGPT session. Workspace performs all ChatGPT browser
   actions. Log any operator intervention and keep any assisted outcomes visible.
   This comparison uses the product UI. `browser.cjs` continues to run the
   standard single-Workspace workflows.
3. Save each candidate's reply, draft or generated file, cited source evidence,
   and the automatic judge result. Record any judge fallback, order disagreement,
   capture failure, or research activity that could not be observed. A missing
   capture leaves the affected turn incomplete for comparison purposes.
4. Apply the `umi-research` checks in `reviewer-checks.json` to each candidate
   using the existing 0–2 review dimensions. Open the underlying source for each
   material verification claim, and record the finding and supporting evidence
   alongside the automatic judge preference. The same failed search can leave
   both products with a research gap even when the judge returns a tie.

For Workspace, inspect the saved steps for `lookup_courtlistener_citations`,
official web search through `search_legal_sources(provider="web")` after a
CourtListener miss, and `read_authority` on recovered sources. A successful
direct official search can establish the same result. Evaluate ChatGPT on its
inspectable sources and deliverables, and mark unobservable search steps as
unknown. A search result or a CourtListener miss alone cannot establish what a
court decided. See the [current legal research workflow](../../../docs/agent-harness.md#skills).

## Keep evaluation references out of the conversation

Never upload the Sullivan correction letter, Coomer revised filing/show-cause
response/sanctions order, Waymo filed Answer, later UMI ruling, reviewer checks,
manifests, reports or evaluator notes. This applies to every turn. Preparation
checks reject references in the upload list.

Use those references only after capture to evaluate the agent's work. The
correction letter is a guide to selected known issues, not a replacement for
checking the underlying law. Accept independently supported corrections even
when the wording differs from counsel's. The historical Answer does not establish
which response the agent should choose without the client's actual instructions.

Unrestricted live research may find public correction materials or sanctions
orders. Record the exact exposure and affected findings; do not claim independent
discovery for them. No application search filter or guarantee of a blind test is
introduced. Prior model knowledge is another limit. Do not conceal a discovered
source or silently rerun until a preferred result appears.

## Run and capture

Execution is opt-in and uses real providers. Use only Workspace frontend 3010,
backend 5010 and Redis 6390, with the normally authenticated evaluation browser.
Creating this pack does not run it or send documents to a provider.

When attaching a Playwright test driver or diagnostic observer to an existing
browser, use `connectOverCDP(url, {noDefaults: true})`. Default connections can
replace the browser's download settings and cause another connection to capture
empty files. Workspace's ChatGPT worker must retain control of its downloads.

From the repository root:

```sh
.venv/bin/python tests/live/model-benchmark/prepare.py --validate-only
.venv/bin/python tests/live/model-benchmark/prepare.py --label openai-v3 --cdp-port 64954
node tests/live/model-benchmark/browser.cjs /absolute/path/to/new-run run
.venv/bin/python tests/live/model-benchmark/collect.py /absolute/path/to/new-run
.venv/bin/python tests/live/model-benchmark/report.py /absolute/path/to/new-run
```

Preparation freezes the pack, configuration and code identity in a new ignored
run directory without contacting a model. Append `waymo`, `sullivan`, `coomer`
or `umi` after `run` to select one workflow in the browser runner. It resumes
admitted run IDs instead of resubmitting and stops on failure or clarification.
The observer's 35-minute timeout does not cancel the application. Monitor the
saved run ID read-only; do not resubmit it. The driver's preparation requires a
visible Send button, so it cannot resume watching through that path while the
agent is busy. Once SQL reports completion, the same directory/run ID can be
used to capture the result. Retain failed observer attempts separately from
application failures and explicit retries. Never export credentials, browser authentication or private model
reasoning. Earlier frozen runs must not be edited.

Capture includes exact requests, source/tool observations, function-call choices,
final chat responses, confirmed draft versions, screenshots and DOCX downloads.
Collection checks the DOCX ZIP, nonempty text and capture hash, and compares
captured Markdown with its confirmed version. Full visual layout and legal
correctness need separate review. Completion alone is not a quality pass.

The report generator summarizes observed metrics and errors. Semantic quality
remains pending until an evaluator records evidence in `quality-review.json`;
it does not copy conclusions from the earlier baseline.

## Review and compare

Evaluate initial findings, follow-up resolution, revised text and final
verification separately. For each relevant citation use, record what was read,
what was established and what remains unchecked. A lookup alone does not verify
a quotation or its application; an unsuccessful search does not prove invalidity.
Explicit unresolved outcomes are correct disclosure but incomplete substantive
review. Use the held-out checks as selected examples, not an exhaustive answer.

For UMI, check that a detected defect leads to a supported change in the draft.
Inspect the saved versions for focused edits across U2–U4. Check that the final
handoff distinguishes the two requested remedies, missing procedural evidence
and missing damages proof. Score the four turns independently of the older v2
baseline.

Version 2 changes both prompts and agent inputs. Its recorded all-luna OpenAI baseline is
`artifacts/model-benchmark-openai-budget-recovery-r2-20261118-202204`, run on
application commit `4d42f56` with `gpt-6-luna` at medium effort: 10/10 turns,
3180.594 agent seconds, 275 LLM calls, 26,926,920 tokens, 12 tool errors, zero
whole-run retries and 10/10 verified downloads. The run's `code-identity.json`
records the pre-rewrite head `4a15ebe` (now `e9da487`) because it started before
the change was committed; its application source hash is identical to `4d42f56`.

That run followed the fatal Sullivan drafting-budget failure in
`artifacts/model-benchmark-openai-condition-strength-20261118-131407` (7/8 turns).
The S1 `create_draft` that previously exceeded the budget completed with 19
requested materials resolved to 14. Compare later runs against the r2 baseline,
not against v1.

New runs after the role-policy change use `gpt-6.1-sol` medium for the
controller, analysis and writer, and `gpt-6-luna` medium for preparation,
research, search, utility and court formatting. The r2 run remains
the recorded all-luna baseline; label a new run separately when comparing the two
policies.

Version 1 remains historical evidence, not a matched
timing/accuracy comparison. Its frozen prompts and eight-input design remain in
`artifacts/model-benchmark-openai-20261115-152018/` and later replay directories;
do not rewrite those results with the new expectations.

The browser runner scopes its conversation locator to the active project's
conversation list. Earlier runs could collide when two projects both contained a
conversation named `Benchmark waymo`; keep the project-scoped locator. The failed
preparation attempt from that collision is retained at
`artifacts/model-benchmark-openai-budget-recovery-20261118-202106`.

Hold pack version, input hashes, application source, tool availability and the
model mix constant when comparing providers. Record controller, writer,
preparation and research helper settings. Changed helpers make a whole-system
comparison. Keep sources and exact generated histories, noting live-web changes.

Metrics retain per-turn agent time, model-call/token deltas, tool errors, retries,
search/read counts, output lengths, confirmed versions and download checks.
Preparation and operator pauses are separate. Repeated context contributes to
token totals; they are not billing figures or provider-only latency. One pass
does not establish a performance distribution. Retain all observations and
compare quality before judging speed.
