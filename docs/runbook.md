# Runbook — macOS local setup and operation

This runbook takes a fresh macOS machine to a running Workspace instance, then
covers the database, Docker runtime, tests and common failures. It assumes the
same host layout used for development: one repository, one local account, one
SQLite database and one project-owned Redis process.

For product behavior and agent design, see the [README](../README.md) and
[agent harness](agent-harness.md). For live evaluation suites, see the
[live suite registry](../tests/live/README.md).

## 1. Topology

| Resource | Value |
| --- | --- |
| Frontend | `http://localhost:3010` |
| Flask API | `http://127.0.0.1:5010` |
| Redis | `127.0.0.1:6390` |
| SQLite database | `instance/zyx-agentic-llms.db` |
| Public configuration | `config/dev-monica.json` |
| Private configuration | ignored root `.env` |
| Durable storage | `instance/workspace/` |
| Process logs and PID records | `instance/dev/` |
| Tokenizer cache | `instance/cache/tiktoken/` |
| Docker image | `zyx-agentic-llms-python-analysis:1` |

`scripts/dev.py` owns six processes: Redis, Flask, the agent Celery worker, the
document-preparation worker, Celery beat and the React dev server. It refuses to
start if any of those ports is already in use, and it stops only process groups it
recorded.

## 2. Prerequisites

macOS 15 on Apple silicon is the tested host. Install the Xcode command-line tools
and Homebrew first:

```sh
xcode-select --install
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
```

Install the host tools:

```sh
brew install python@3.11 node@22 redis antiword
brew install --cask docker
```

- `python@3.11` — the project virtual environment. Homebrew keeps it keg-only, so
  `python3.11` may not be on `PATH`; use the prefix path shown below. If Homebrew
  no longer offers 3.11, create a 3.11 environment with Miniforge/conda and use
  that interpreter instead. Do not build the project environment with Python 3.12
  or newer unless the dependency set has been revalidated.
- `node@22` — React build and Playwright. Homebrew may keep it keg-only; if `node`
  is not found, run `brew link --overwrite node@22` or add
  `/opt/homebrew/opt/node@22/bin` to `PATH`.
- `redis` — the `redis-server` executable; Workspace starts its own process.
- `antiword` — legacy `.doc` extraction.
- Docker Desktop — isolated Python, LibreOffice recalculation and PDF export.
- Optional: `brew install tesseract` for local image OCR, including scanned
  public PDFs read by the Workspace agent worker. The worker needs Tesseract
  with the English language data on its path.

Verify:

```sh
"$(brew --prefix python@3.11)/bin/python3.11" --version
node --version
npm --version
redis-server --version
docker --version
docker info
```

Open Docker Desktop once after installation and wait for `docker info` to succeed.
A missing Docker engine is not a startup failure; Python execution and PDF export
return a tool error instead.

## 3. Python environment

From the repository root, create a project-local environment. Do not reuse another
project's virtual environment.

```sh
"$(brew --prefix python@3.11)/bin/python3.11" -m venv .venv
.venv/bin/python -m pip install --upgrade 'pip<24.1'
.venv/bin/python -m pip install -r requirements.txt
```

`pip<24.1` is required by the retained legacy document parser's package metadata.
If installation fails on that package, confirm the pip version before changing
anything else.

Verify imports:

```sh
.venv/bin/python -c "import flask, celery, sqlalchemy, tiktoken; print('ok')"
```

## 4. Private configuration

```sh
cp .env.example .env
chmod 600 .env
.venv/bin/python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Put the generated value in `ZYX_FLASK_SECRET_KEY`. Fill the rest:

| Variable | Purpose |
| --- | --- |
| `ENVIRONMENT` | Must remain `dev-monica`. |
| `ZYX_FLASK_SECRET_KEY` | New, project-specific session signing key. |
| `ZYX_REDIS_URL` | Must be `redis://127.0.0.1:6390/0`. |
| `ZYX_CELERY_QUEUE` | Must keep the `zyx-agentic-llms.dev` prefix. |
| `OPENAI_API_KEY` | Provider credential. |
| `MODEL_PROVIDER` | `openai`; no other adapter is implemented. |
| `WORKSPACE_MODEL_<ROLE>` | Optional override such as `openai:gpt-6.1-sol`. Defaults live in `config/models.json`. |
| `WORKSPACE_EFFORT_<ROLE>` | Optional reasoning-effort override. |
| `WORKSPACE_LEGAL_ENABLED` | `1` enables legal tools; `0` removes them. |
| `WORKSPACE_HANDOFF_PRESENTATION` | `1` opts new runs into presentation version 1: full requested documents in Output, concise chat handoffs, checked research application and copied-large-table prevention. Default off. Restart API and agent worker after changes; accepted runs retain their frozen version. |
| `LEGAL_API_TIMEOUT_SECONDS` | Optional CourtListener API request/response deadline; default `20`. |
| `LEGAL_SOURCE_TIMEOUT_SECONDS` | Optional web/PDF source download deadline; default `45`. |
| `OPENAI_STREAMING` | `1` streams worker provider calls (default); `0` restores the unary request path. |
| `OPENAI_STREAM_READ_TIMEOUT_SECONDS` | Idle read deadline between streamed events before the attempt is retried; default `90`. |
| `OPENAI_STREAM_HEARTBEAT_SECONDS` | Lease/cancellation heartbeat during a streamed call; default `30`. |
| `OPENAI_STREAM_NO_PROGRESS_SECONDS` | Maximum time between semantic events before the attempt is retried; default `180`. Transport keepalive bytes do not reset it. |
| `OPENAI_STREAM_CONNECT_TIMEOUT_SECONDS`, `OPENAI_STREAM_WRITE_TIMEOUT_SECONDS`, `OPENAI_STREAM_POOL_TIMEOUT_SECONDS` | Optional transport deadlines for streamed calls; defaults `15`, `30` and `15`. |
| `WORKSPACE_LIVE_PROGRESS` | `1` (default) publishes throttled live step activity; `0` disables it. |
| `WORKSPACE_LIVE_PROGRESS_SECONDS` | Worker flush interval for live activity; default `2.5`. |
| `WORKSPACE_LIVE_PROGRESS_CHARS` | Maximum stored live snapshot length; default `2000`. |
| `FREE_LAW_API_TOKEN` | Optional CourtListener token; anonymous access is rate-limited. |
| `ZYX_DATABASE_URL` | Optional absolute SQLite URL inside this project's `instance/`. |
| `ZYX_WORKSPACE_STORAGE_DIR` | Optional absolute storage directory under `instance/`. Use a different directory for each independent database that stores uploads or generated files. |
| `ZYX_AWS_REGION` | Optional, for cloud OCR. |
| `AGENT_PYTHON_IMAGE` | Optional image override; defaults to the tag below. |

Model defaults live in `config/models.json`. There is no fast/deep mode: each run
saves one model settings snapshot. See
[model settings](model-settings.md).

Startup discards inherited `DATABASE_URL`, `REDIS_URL`, `FLASK_SECRET_KEY`,
Cognito settings and external `PYTHONPATH`. Normal database overrides must be an
absolute SQLite file inside `instance/`; Redis must use port 6390. Invalid values
fail startup instead of connecting to another application.

For cloud OCR, create `.private/aws/credentials` with a `[workspace]` profile and
mode 600; the client never falls back to global AWS credentials.

## 5. Token budgets and tokenizer cache

Document reading uses `DOCUMENT_READING_INPUT_TOKENS=128000` for each new rendered
source batch and `READING_NOTES_BRIEF_TOKENS=8000` for the active working brief.
Detailed notes and previous revisions stay in SQL artifacts. Compact progress
metadata has a separate allowance of up to the brief limit. Lower the source
batch setting in the ignored root `.env` to reduce per-step reading size; restart
the API and agent worker after configuration changes. These settings do not cap
total controller context or move the existing 80%-of-usable-input compaction
threshold. See [reading behavior and coverage](agent-harness.md#reading-for-a-purpose-with-explicit-coverage).

These limits apply to different objects:

| Limit | Default | Behavior |
| --- | ---: | --- |
| New source-reading batch | 128,000 estimated tokens | Original text plus its rendered metadata, paged by the reader and reduced for available context. |
| Active reading notes | 8,000 estimated tokens | Pinned brief, questions and references; detailed entries stay saved separately. Oversized note updates return a tool error. |
| Conversation summary | 4,000-token target | Valid overruns are accepted when the complete controller input fits. |
| Complete controller input | 919,952 estimated tokens for the default 1,050,000-token models | Model window minus 128,000 reserved response tokens and 2,048 safety tokens; explicit response limits change this allowance. |
| Start conversation compaction | 80% of usable input, approximately 736,000 tokens with those defaults | Compact older completed history; retain the full SQL record. |

The response reservation and source-reading batch happen to use the same 128k
number; they are independent. Compaction means replacing older conversation
exchanges in subsequent model inputs with a generated summary. Reading notes
remain separate. Before compacting presented reading/research activity not yet
covered by a note decision, the controller must save notes or confirm no update
is needed. If ordinary compaction still cannot fit the complete input, at most
two summary-shortening calls are attempted. A slight overrun of the 4k target
alone does not cause failure or another call.

The offline guard blocks network access, so prewarm public tokenizer data once:

```sh
.venv/bin/python scripts/cache_tokenizers.py
```

This downloads tokenizer files only; it makes no model request.

## 6. Frontend dependencies

```sh
npm --prefix frontend ci --legacy-peer-deps
```

`--legacy-peer-deps` matches the retained React 19 / react-scripts combination.
The frontend reads public configuration from `config/dev-monica.json`; it never
reads backend credentials.

## 7. Docker runtime

Build the isolated execution image:

```sh
docker build -t zyx-agentic-llms-python-analysis:1 backend/python_runtime
```

Smoke test:

```sh
docker run --rm --entrypoint /opt/python/bin/python \
  zyx-agentic-llms-python-analysis:1 -c "import pandas, openpyxl; print('ok')"
```

The image contains Python, pandas, openpyxl, LibreOffice Calc and Writer. It is
used for `python_run`, workbook recalculation, workbook checks and PDF export.
Each call starts a fresh container with its own deadline and a non-root user.

Without Docker:

- Markdown, HTML and DOCX downloads work.
- `python_run` and PDF export return a tool error.
- Spreadsheet preparation still extracts text and profiles without executing code.

Rebuild the image after changing `backend/python_runtime/`.

## 8. Database

SQLite is the authoritative store. macOS ships the `sqlite3` CLI and library, so
there is no database server to install or start. The database file, migration
history, local account, runs, steps, artifacts and conversation state all live in
`instance/zyx-agentic-llms.db`.

Migrations run automatically on start:

```sh
.venv/bin/python scripts/dev.py start
```

To run them explicitly:

```sh
.venv/bin/python -m flask --app backend.app:create_app db upgrade
```

Inspect read-only:

```sh
sqlite3 -readonly instance/zyx-agentic-llms.db ".tables"
sqlite3 -readonly instance/zyx-agentic-llms.db "select id,status,phase from workspace_runs order by created_at desc limit 5;"
sqlite3 -readonly instance/zyx-agentic-llms.db "select sequence,kind,name,state from agent_steps where run_id='<run-id>' order by sequence;"
```

Back up while the application is stopped, or use SQLite's online backup:

```sh
sqlite3 instance/zyx-agentic-llms.db ".backup 'instance/zyx-agentic-llms.backup.db'"
```

Fresh reset (only when you intend to lose local data):

```sh
.venv/bin/python scripts/dev.py stop
mv instance/zyx-agentic-llms.db instance/zyx-agentic-llms.db.before-reset
# Optional: discard queued Redis jobs too.
rm -f instance/redis/*
.venv/bin/python scripts/dev.py start
```

A fresh database receives the migration baseline and no account. Never delete or
upgrade a database belonging to another checkout.

To preserve the local owner's history from the `0005_project_contexts`
baseline, use the one-time transfer command with a new database and storage
directory. It opens the original database read-only and builds the destination
on the fresh `0006_external_agent_sessions` baseline.

```sh
.venv/bin/python -m scripts.transfer_workspace_history --dry-run \
  --backup-root instance/evaluation-inputs --backup-root artifacts
```

Use the same backup directories for the transfer. Stop the owned Workspace
services when no work is active, then remove `--dry-run`. Review the JSON report
for file availability before switching `ZYX_DATABASE_URL` and
`ZYX_WORKSPACE_STORAGE_DIR` in the ignored root `.env`. For the default
transfer destinations, point them to the absolute paths for
`instance/workspace-primary.db` and `instance/workspace-primary`. Use an
unused logical database on the owned Redis instance and a separate
`zyx-agentic-llms.dev` queue namespace. Rotate the signing key for the new
database so the browser requires a fresh login. Keep the previous private
configuration for rollback. Start Workspace and sign in with the existing local
owner credentials.

## 9. Start, stop and first account

```sh
.venv/bin/python scripts/dev.py start
.venv/bin/python scripts/dev.py status
.venv/bin/python scripts/dev.py stop
```

Expected status lists `redis`, `backend`, `agent`, `documents`, `beat` and
`frontend` as running. Open `http://localhost:3010` and create the local account
on first visit. Account creation closes after the first account; there is no email
verification or password recovery.

Follow logs:

```sh
tail -f instance/dev/backend.log
tail -f instance/dev/agent.log
tail -f instance/dev/documents.log
tail -f instance/dev/frontend.log
```

`start` fails if a port is occupied. It does not attach to or stop the other
process.

## 10. Verification

Backend, offline (mocked providers, temporary databases, no paid calls):

```sh
ZYX_E2E=1 .venv/bin/python -m pytest -q -p tests.offline_guard
```

To replay the scanned *Brooks* and *Dill* orders, place their original two-page
PDFs in `instance/evaluation-inputs/model-benchmark-umi/reviewer-only/` as
`brooks-official-141780.pdf` and `dill-official-140040.pdf`. The test checks
their SHA-256 hashes before running local Tesseract. The downloads are fixture
setup. The replay itself uses the saved bytes and blocks external network
calls. [Brooks order](https://courts.delaware.gov/opinions/download.aspx?ID=141780)
· [Dill order](https://courts.delaware.gov/opinions/download.aspx?ID=140040)

```sh
ZYX_E2E=1 ZYX_AUTHORITY_OCR_REPLAY=1 \
  .venv/bin/python -m pytest -q -p tests.offline_guard \
  tests/test_authority_research.py -k official_scanned_pinpoints
```

Backend with real isolated Redis/Celery and Docker:

```sh
ZYX_E2E=1 ZYX_REPLAY_E2E=1 ZYX_PYTHON_LIVE=1 \
  .venv/bin/python -m pytest -q -p tests.offline_guard
```

Frontend, from `frontend/`:

```sh
CI=true npm test -- --watch=false --runInBand
npm run build
npm run test:e2e
```

Record the date, code identity, enabled flags and actual result for each check.
See [validation records](workspace-replay-results.md) for measured results.
Offline backend success does not mean the opt-in Docker/Redis checks or browser
suite ran; execute those separately when needed.

The replay suite launches its own Redis and containers. It never points at the
running local database, Redis namespace or storage.

### Dedicated ChatGPT browser (optional comparison transport)

The browser driver uses its own persistent Chrome profile, never the personal
browser profile or existing tabs. Install the Python requirements, launch the
dedicated Chrome window, and sign in to ChatGPT there once:

```sh
.venv/bin/python scripts/chatgpt_chrome.py launch
.venv/bin/python scripts/chatgpt_chrome.py status
.venv/bin/python scripts/chatgpt_chrome.py stop
```

The profile lives in ignored `instance/chatgpt_chrome_profile/`; cookies are
never read or exported. The browser listens only on loopback CDP
`http://127.0.0.1:9333`. Optional settings are documented in `.env.example`:
`CHATGPT_BROWSER_CDP_URL`, `CHATGPT_CHROME_PROFILE_DIR`,
`CHATGPT_CHROME_PATH`, `CHATGPT_BROWSER_TIMEOUT_SECONDS`,
`CHATGPT_BROWSER_ACTION_TIMEOUT_SECONDS`, `CHATGPT_BROWSER_LOCK_WAIT_SECONDS`
and `CHATGPT_BROWSER_LOCK_PATH`. If the driver reports `login_required` or
`human_verification_required`, complete that step manually in the dedicated
Chrome window, then retry.

## 11. Live evaluations

Live suites make real paid provider calls and use the signed-in local account.
Read the [live suite registry](../tests/live/README.md) first.

The three-workflow legal benchmark:

```sh
.venv/bin/python tests/live/model-benchmark/prepare.py --validate-only
.venv/bin/python tests/live/model-benchmark/prepare.py --label openai-v2 --cdp-port 64954
node tests/live/model-benchmark/browser.cjs /absolute/path/to/new-run run
.venv/bin/python tests/live/model-benchmark/collect.py /absolute/path/to/new-run
.venv/bin/python tests/live/model-benchmark/report.py /absolute/path/to/new-run
```

The browser runner connects over CDP to an already signed-in Chrome. Launch one
with a dedicated profile, for example:

```sh
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
  --remote-debugging-port=64954 \
  --user-data-dir="$PWD/instance/browser-evaluation"
```

Sign in at `http://localhost:3010` in that window and leave the tab open. Do not
export cookies or credentials.

For query-free document reading, use the separate
[document-reading pack](../tests/live/document-reading/README.md). It exercises
historical whole-brief review and paper comparison. Evaluator references, including
the correction letter, must never enter uploads, Python inputs, follow-ups or
model grading. Open web research may still expose later commentary; the pack
records that exposure and continues. Completion, legal correctness and independent
discovery are evaluated separately.

The model-benchmark browser observer stops watching after 35 minutes; that does
not cancel an admitted application run. Inspect the saved run ID with
`.venv/bin/python tests/live/model-benchmark/status.py /absolute/path/to/run` and inspect SQL/logs
read-only. Do not click Send again. The shared browser driver's preparation stage
waits for a visible Send button, so restarting it while the agent is busy may fail
before observation resumes. Once SQL reports completion, the existing run directory
can be passed to the same runner to capture its result without a new submission.
Keep observer errors distinct from application failures. Collect available evidence
after either outcome; leave frozen reports unchanged.

## 12. Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `Port 3010 belongs to another process` | Another app owns the port. Find it with `lsof -nP -iTCP:3010 -sTCP:LISTEN`. Stop the owner or free the port; do not change `config/dev-monica.json` casually. |
| `Create the project .venv before starting Workspace` | The venv is missing or at another path. Repeat section 3 from the repository root. |
| `Install redis-server and Node/npm on the host` | Homebrew tools are not on `PATH`. Reinstall and confirm `which redis-server npm`. |
| `Workspace must use its own local Redis port` | `ZYX_REDIS_URL` is not `127.0.0.1:6390`. Restore the template value. |
| `Local Workspace database must be a SQLite file inside this project instance directory` | `ZYX_DATABASE_URL` is relative, non-SQLite or outside `instance/`. Use an absolute path inside this checkout. |
| pip fails resolving a legacy document package | Confirm `.venv/bin/python -m pip --version` is below 24.1. |
| Tokenizer download fails | Check network access and rerun `scripts/cache_tokenizers.py`. Offline tests fail without the cache. |
| `python_run` reports Docker unavailable | Start Docker Desktop and run `docker info`; rebuild the image if it is missing. |
| PDF export fails | The Docker image or LibreOffice is missing; rebuild `backend/python_runtime`. |
| Preparation stays `summarizing` or `failed` | Check `instance/dev/documents.log` and the document's saved preparation attempt records. Separate parsing from navigation-summary time. Do not re-upload while preparation is active. Explicit Retry on failure preserves completed parsing, indexing and section work; re-upload is needed only when original bytes are missing or corrupt. See [compact preparation](agent-harness.md#compact-document-preparation). |
| A run stays `running` on one step | Check `instance/dev/agent.log`, the saved step and `scripts/dev.py status`. Research, drafting or multi-batch compaction can occupy a step while calls continue. Do not resubmit an active run or edit SQL. Explicit Retry is for a stopped/failed run and resumes saved work. |
| Missing paragraph location or `no_match` | Inspect the file's location capabilities and exact supplied source unit. Extraction indexes are not native paragraph labels. Use original reads or a new discovery search as appropriate; a failed location does not establish a false citation. |
| A quotation is located but its citation or attribution is unresolved | Treat those fields separately. Inspect the reason and original context or continue primary research; verified wording alone does not verify attribution or legal support. |
| Invalid material/artifact ID before drafting | Copy the exact saved operation-result ID. A file ID, preparation-version ID, or mistyped ID is not interchangeable. Validation occurs before writer generation; the controller may correct the call. |
| Notes checkpoint pending | The controller must use `save_reading_notes` or `confirm_reading_notes_current` with the supplied checkpoint and revision. This does not require a user answer. Check notes/review artifacts if it fails. |
| Compaction stops the run | Inspect the specific error: empty/incomplete summary, ownership/version failure, or complete input still too large. Summary length above 4k alone is allowed. Preserve saved batches and notes; explicit Retry resumes valid work. |
| Worker exits with `SIGABRT` / `objc[...] fork()` | macOS Objective-C fork-safety crash. `scripts/dev.py` sets `OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES`; restart services and retry the preparation. |
| `context_budget` tool error | The selected material set is too large. Keep one research snapshot per topic plus the passages actually needed, or shorten the draft/instructions. Repeating the same selection fails again. |
| `database is locked` | More than one backend/worker set is writing, or a CLI write transaction is open. Stop stray processes and use `sqlite3 -readonly` for inspection. |
| Signed out or CSRF error after restart | Reload the page and sign in again. The signing key must stay stable in `.env`. |
| Frontend loads but API calls fail | Confirm 5010 is listening and the frontend proxy was regenerated by `npm start`. |
| `workspace processes are already running` | Run `scripts/dev.py status`, then `stop` before `start`. |
| Tests cannot reach the network | Expected under `tests.offline_guard`; prewarm tokenizers and keep provider calls mocked. |

## 13. Data layout and cleanup

| Path | Contents | Safe to delete? |
| --- | --- | --- |
| `instance/zyx-agentic-llms.db` | Runs, steps, artifacts, documents, account | No, unless resetting |
| `instance/workspace/sources` | Prepared source files | No |
| `instance/workspace/python` | Python execution files | No |
| `instance/workspace/exports` | Generated exports | No |
| `instance/redis/` | Redis append-only data | Only with a full reset |
| `instance/dev/` | Logs, PID records, beat schedule | Logs yes; `processes.json` only while stopped |
| `instance/cache/tiktoken/` | Public tokenizer cache | Yes; re-run the cache script |
| `instance/browser-evaluation/` | Dedicated Chrome profile | Yes, when not in use |
| `artifacts/` | Ignored run evidence and reports | Yes, after recording the run |
| `.env`, `.private/` | Local secrets and private records; personal notes may live under `.private/notes/` | Never commit private contents; rotate exposed credentials |

Before deleting anything, confirm it belongs to this repository. Workspace never
reads another checkout's database, Redis, storage or virtual environment.

## Optional review and saved error details

`analyze_material` offers ordinary analysis and optional saved-draft review. The
retired `WORKSPACE_SAVED_DRAFT_REVIEW` environment entry can be removed from local
configuration; it no longer makes review mandatory or disables the mode. Legal
issue planning and research follow-up retain their independent existing settings.

Expand **Steps and saved results**, then **View error details** on an operation
error to inspect retained validation failures and reviewer output. Records remain
available after completion and supported Retry, subject to normal source access.
The authenticated endpoint is
`GET /api/workspace/runs/<run_id>/steps/<step_id>/diagnostics`. Detailed records
are not included in normal status polls or controller/compaction history.

Review errors return to the controller. One corrective reviewer retry is allowed
for unchanged work; repeated unchanged errors then require a different useful
next action. A failed optional review is not a successful verification. The
controller must preserve consequential limitations and known substantive issues.
Do not edit SQL to restart a review, clear evidence checks, or force publication.

For offline checks, use the existing project tokenizer cache to avoid a
collection-time download when modules load before application configuration:

```sh
TIKTOKEN_CACHE_DIR="$PWD/instance/cache/tiktoken" ZYX_E2E=1 .venv/bin/python -m pytest -q -p tests.offline_guard tests/test_execution_reliability.py
```

No production database changes or migrations are needed for these records.
