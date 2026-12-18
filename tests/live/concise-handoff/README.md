# Concise handoff live checks

This pack tests the approved writing and publication changes using Workspace only.
It does not compare ChatGPT or test new legal-discovery capability.

## Fresh audit case

Create one fresh project and conversation in the normal signed-in local Workspace.
Upload only the three files listed in `scenarios.json`, then submit `prompts/A1.txt`.
The request requires a saved findings table and revised announcement without telling
the agent which statements are unsupported. `reviewer-checks.json` is evaluator
material and must never be uploaded or placed in a model request.

Freeze the case without contacting a provider:

```sh
.venv/bin/python tests/live/suite_prepare.py tests/live/concise-handoff --label workspace-openai-sol --model openai-sol
```

Browser source preparation and submission use real providers and require the
explicit authorization given for this implementation. Use the normal account;
do not export authentication or modify historical projects.

## Fast presentation and writer replays

`replay.py` reads the frozen earlier filing and UMI evidence. It uses original
assignments, actual completed drafts, recorded question outcomes and accepted
review status as completed-work inputs. Historical final replies and evaluator
rubrics are excluded from model inputs. The writer replay additionally uses the
actual supplied originals and verified source passages from the filing run.

Replays use a fresh isolated SQLite database under their new ignored artifact
directory and the existing production model helpers. They do not connect to the
normal application's database or Redis, mutate historical runs, perform source
searches or fetch legal sources. They are presentation-stage and writer-stage
real-model checks, not exact historical prompt replays or independent discovery.

The script requires both `--live` and `ZYX_LIVE_HANDOFF=1` for paid calls. Running
without `--live` prepares and validates the frozen inputs only.

```sh
.venv/bin/python tests/live/concise-handoff/replay.py
ZYX_LIVE_HANDOFF=1 .venv/bin/python tests/live/concise-handoff/replay.py --live
```

Record prompt and source hashes, actual model/effort, successful-call usage,
provider failures, validation recoveries, elapsed time and actual resulting text.
Preserve every attempt. Do not pass a test solely because the chat got shorter.

## Read-only collection of the fresh audit

After the exact fresh run completes, collect its evidence without changing the
application database or triggering a model request:

```sh
.venv/bin/python tests/live/concise-handoff/collect.py \
  --run-id RUN_ID --project-id PROJECT_ID --output-run /absolute/path/to/frozen-run
```

The collector requires an exact run and project match, uses SQLite read-only
mode, and creates a new timestamped evidence directory. It records the immutable
published revision, sanitized tool choices, turn metadata, source preparation
records and usage attributable to the fresh conversation. It does not export
authentication, account secrets, browser state or private model reasoning.
Source-file accessibility in the browser still requires checking the existing
Steps and Output actions in the UI; saved records alone do not prove rendering.
