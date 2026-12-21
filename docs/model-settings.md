# Model settings

Workspace uses role-based defaults and a composer model catalog. There is no
fast/deep mode.

## Where model choices are set

Model choices are resolved from these sources:

| Layer | Location | Purpose |
| --- | --- | --- |
| Committed defaults | `config/models.json` | The only place the actual role → model choices are defined |
| Optional overrides | `WORKSPACE_MODEL_<ROLE>`, `WORKSPACE_EFFORT_<ROLE>` in `.env` | Change one role without editing the committed defaults |
| Composer choices | `config/model_catalog.json` | Select controller, analysis and writer models; other roles retain their configured defaults |
| Per-run snapshot | `WorkspaceRun.data_json["model_settings"]` | Freeze the resolved table for retries and audit |

Edit `config/models.json` to change the default model for a role. Use the
environment overrides only when a deployment needs a different value.

## Defaults

| Role | Model | Effort | Used for |
| --- | --- | --- | --- |
| `preparation` | `gpt-6-luna` | medium | Uploaded-document summaries and navigation records |
| `controller` | `gpt-6.2-sol` | medium | Next-action and tool-choice decisions |
| `analysis` | `gpt-6.2-sol` | medium | `analyze_material` findings |
| `writer` | `gpt-6.2-sol` | medium | `create_draft` and `revise_draft` |
| `research` | `gpt-6.2-sol` | medium | Authority discovery and legal-source search |
| `search` | `gpt-6-luna` | medium | Standalone web-search synthesis |
| `utility` | `gpt-6-luna` | medium | Compaction, conversation brief, editor-write check |
| `court_format` | `gpt-6-luna` | medium | Pleading format resolution |

These are role defaults, not a claim that a particular model is optimal or that
research/extraction requires no reasoning. Evaluation records retain every role's
model and effort so a helper change is visible in whole-system comparisons.

## Optional overrides

These are optional. They exist so a deployment can change one role without
editing the committed defaults.

```dotenv
WORKSPACE_MODEL_CONTROLLER=openai:gpt-6.2-sol
WORKSPACE_MODEL_PREPARATION=openai:gpt-6-luna
WORKSPACE_EFFORT_VERIFIER=high
```

The value may be `provider:model` or just `model` (provider defaults to
`openai`). Invalid providers, models or efforts fail at settings load rather than
silently falling back.

## Per-run snapshot

At admission, `attach_model_settings()` resolves the table and saves it in the
run's `data_json` as `model_settings`. Resubmissions, retries and saved-run
inspection reuse that snapshot even if `config/models.json` or the environment
changes later.

The browser sends `model_selection` as a catalog key. New runs freeze the
resolved settings; existing runs, including saved GPT-6.1 Sol runs, retain their
snapshots. New GPT-6.2 Sol runs explicitly send `medium` reasoning effort.

Compare-products runs target GPT-6.2 Sol Medium in ChatGPT's dedicated browser.
The driver pins the named model and checks the reasoning level before upload,
then reads the selection again immediately before Send. It does not fall back
to the account's default model when selection fails. Capture-only recovery
retains its existing behavior and never resends the prompt.

## Historical rows

Runs admitted before role settings may contain obsolete `assistant_mode`,
`model` or `selected_model` fields. Those fields are historical metadata and are
ignored. A run without a `model_settings` snapshot resolves the current table.

New runs never write the obsolete selector fields. No fast/deep branch exists.

## Changing a model

1. Edit `config/models.json`, or set the role override in `.env`.
2. Restart the backend and workers.
3. New runs use the new table. Existing runs keep their saved snapshot.

## Code map

| Concern | Location |
| --- | --- |
| Load defaults and overrides | `backend/ai/model_settings.py` → `load_model_settings()` |
| Current default for one role | `default_model_setting(role)` |
| One role for a run | `run_model_setting(data, role)` |
| All roles for a run | `run_model_settings(data)` |
| Freeze settings into a run | `attach_model_settings(data, previous)` |
| Default table | `config/models.json` |
