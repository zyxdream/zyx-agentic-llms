# Neutral Excel request live suite

Three sequential turns in one fresh chat: inspect the workbook and write a review, recalculate and update Output, then inspect the delivered workbook and revise the handoff.

Uses the unchanged synthetic fixtures in `tests/live/excel-damages/fixtures/`. Their filenames, sheet labels, email and notes retain legal framing. This tests ordinary spreadsheet requests against those inputs, not a completely neutral business dataset. No legal knowledge is needed to perform the requested operations.

Keep legal capability enabled and let the controller select tools, domain and skills. Capture all calls and distinguish visible legal banner/catalogue from loaded procedure and analysis/writer addenda. Reviewer checks are never uploaded. Preserve the original suite and every historical run.

```sh
.venv/bin/python tests/live/suite_prepare.py tests/live/excel-neutral --label skills-audit --cdp-port 64954
node tests/live/suite_browser.cjs /absolute/path/to/new-run run
```

Live upload preparation and execution contact paid providers; use only when authorized. Capture request/response logs through the local proxy and restore owned services afterward without changing `.env`.

The collector can run without the raw capture proxy. It writes
`audit/audit.json` and `audit/README.md` with turn, tool, skill, domain and legal
evidence; `calls` is 0 and prompt-component token estimates are omitted. Actual
token usage remains in SQL and the worker log. Raw capture is a separate
evidence mode.
