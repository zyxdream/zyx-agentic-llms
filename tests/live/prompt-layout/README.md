# Prompt-layout benchmark

Paired E1–E3 benchmark for comparing prompt layout and project-summary effects.

## Arms

| Arm | Layout | Project summary | Purpose |
| --- | --- | --- | --- |
| `baseline` | v2 single JSON context | off | Old baseline |
| `layout` | v3 session-memory messages | off | Isolate message organization |
| `project` | v3 session-memory messages | on | Measure project familiarity |

Each arm has three conversations: `rep-1`, `rep-2`, `rep-3`. Each conversation runs E1 (review), E2 (recalculate) and E3 (variance). Project documents are uploaded once per arm and reused across its repetitions.

## Important: enable the benchmark switch

The backend only honors `prompt_layout` and `project_summary` when:

```sh
ZYX_PROMPT_LAYOUT_BENCHMARK=1
```

is present in the ignored root `.env` before `scripts/dev.py start`.

Without it, the fields are stripped and every arm runs the normal v3 layout.

## Prepare

```sh
.venv/bin/python tests/live/suite_prepare.py tests/live/prompt-layout --label prompt-layout --cdp-port 64954
node tests/live/suite_browser.cjs /absolute/path/to/run prepare
```

## Run with capture

Start the local logging proxy, add `ZYX_PROMPT_LAYOUT_BENCHMARK=1` and
`OPENAI_BASE_URL=http://127.0.0.1:8799/v1` to `.env`, restart dev services, then:

```sh
node tests/live/suite_browser.cjs /absolute/path/to/run run
```

For a one-repetition smoke run:

```sh
node tests/live/suite_browser.cjs /absolute/path/to/run run baseline rep-1
node tests/live/suite_browser.cjs /absolute/path/to/run run layout rep-1
node tests/live/suite_browser.cjs /absolute/path/to/run run project rep-1
```

The fifth argument filters conversations. Preparation still prepares the whole arm.

## Collect

```sh
.venv/bin/python tests/live/prompt-layout/collect.py \
  --run /absolute/path/to/run \
  --raw /absolute/path/to/proxy.jsonl \
  --out /absolute/path/to/report
```

This writes:

- `calls.csv` — every provider call with arm, repetition, turn, tokens, cache and duration
- `turns.csv` — per-turn aggregates
- `arms.csv` — arm aggregates
- `README.md` — generated report tables

## Compare correctly

- Use 3–5 repetitions per arm; compare medians and confidence intervals.
- Report first-call and whole-turn metrics separately.
- Report cache cold/warm state; do not compare a cold first call to a warm one.
- Report provider time and wall time separately.
- Keep reviewer checks separate from transport metrics.
- Add provider price rates to compute cost from `calls.csv`; the repository has no price table.

## Expected files

The collector maps calls to turns using the suite state timestamps. If a call falls outside every turn window, it is marked `unassigned` and should be inspected rather than silently attributed.
