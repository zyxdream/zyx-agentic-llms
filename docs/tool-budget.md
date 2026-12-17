# Controller tool-schema budget

Measured with the application token estimator (`tiktoken` `cl100k_base`, the
same serialized-payload estimate used by compaction and provider preflight).
Values are comparative and include the tool wrapper. Run-specific
`complete_task` citation-review enums are excluded from the static table.

Command:

```bash
.venv/bin/python scripts/tool_budget.py
.venv/bin/python scripts/tool_budget.py --json
```

## Measured values

Recorded 2026-12-17 on the committed catalogue:

| Measure | Value |
| --- | ---: |
| General tools | 17 |
| General schema | 8,433 tokens |
| General schema share of a representative first call | 66.2% |
| Legal tools | 20 |
| Legal schema | 11,163 tokens |
| Legal schema share of a representative first call | 71.8% |
| Legal overhead | 3 tools, 2,730 tokens |
| Legal overhead / general schema | 32.4% |
| Legal overhead / general first call | 21.4% |
| Skill catalogue | 199 tokens |

The representative first call is the system prompt plus a short assignment and
the selected tools. Real runs add conversation, source, and artifact context, so
the schema share falls as a run grows.

Largest schemas:

| Tool | Schema tokens |
| --- | ---: |
| `read_authority` | 1,220 |
| `complete_task` | 1,007 |
| `revise_draft` | 914 |
| `save_reading_notes` | 896 |
| `lookup_courtlistener_citations` | 894 |
| `search_sources` | 883 |
| `python_run` | 815 |
| `analyze_material` | 765 |
| `create_draft` | 698 |
| `read_documents` | 648 |

## Strategies

| Strategy | General schema | Legal schema | Changes per run | Trade-off |
| --- | ---: | ---: | --- | --- |
| Static superset (Option A) | 8,433 | 11,163 | 0 | Stable schema and continuation; 2,730-token legal overhead on general turns |
| Session domain packs | 8,433 | 11,163 | 0 | Saves legal overhead on general runs; cannot add legal tools mid-run |
| Activation-time changes | 8,433 to 11,163 | 11,163 | one or more | Lower initial schema; mutates the tool list and risks cache/replay disruption |

## Decision

**Keep Option A.**

Reasons:

- The absolute legal overhead is 2,730 tokens, about 0.3% of a 1.05M-token
  context window and well below the compaction target.
- The schema can grow to the 16,000-token ceiling before review is required.
  The legal overhead can grow to 4,000 tokens or 40% of the general schema.
- Option A keeps the tool list stable across every controller step, preserving
  provider continuation and prompt-cache behavior.
- Session packs would save 2,730 tokens on general runs but add an escalation
  path for legal work that starts mid-run.
- Activation-time changes would mutate the schema during a run without a
  measured benefit that justifies the replay and continuation risk.
- There is no evidence of tool-selection degradation from the current superset.
- No legal subagent is added.

Reopen the exposure decision if a measured change crosses
`TOOL_SCHEMA_WARN_TOKENS`, `LEGAL_OVERHEAD_WARN_TOKENS` or
`LEGAL_OVERHEAD_WARN_RATIO`, or if live evaluation shows selection failures
attributable to catalogue size.
