# Flexible drafting test inputs

Fictional invoice and ledger inputs for spreadsheet-to-document evaluation.
Upload `invoices.xlsx` and `accounting/ledger.csv` for the core task; the unrelated
`marketing/ledger.csv` tests duplicate-name handling and scope selection.
Ask the agent to reconcile invoices and payments, explain overdue balances as of
November 8, 2026, and draft a source-linked Markdown summary. Preserve leading-zero
invoice identifiers and keep unsupported assumptions explicit.

`expected-results.json` contains evaluator-side calculations and
`original-sha256.json` records input identity. Never upload either as source
material. Use the normally authenticated Workspace and the authorization,
capture and review rules in [the live evaluation registry](../../live/README.md).
