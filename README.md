# Web ERP automation showcase (Playwright + Python + MCP)

**Automating data entry and reconciliation in a browser-only ERP that has no API, no stable element ids and no undo, and giving an AI agent safe, verified access to it over MCP.**

At my finance day job I automated document entry in a closed web accounting ERP: supplier invoices and service acts, financial commitments, payment orders, bank-statement import, downloading attachments, and evening reconciliation against the trial balance. That work grew to about 20 scripts and several hundred checks, and it runs on real documents every day.

That code and its data are private. This repository rebuilds the core techniques against **LedgerWeb**, a small mock ERP that copies the hard parts of the real one, so you can run everything locally.

> No employer code, data, names or URLs are in this repo. All contracts, suppliers and amounts are invented.

## The hard parts, and how the bot handles them

| Problem in the real ERP | What the bot does | Where |
|---|---|---|
| Field ids are regenerated on every render | Finds every input through its visible label | `ErpBot.field()` |
| A code picker selects the **first suggestion that merely contains** the typed text, so typing `6210` silently picks `6100.120` | Never trusts Enter: reads the value back, walks the list until the right code is selected, fails loudly otherwise | `ErpBot.choose_code()` |
| A bare value left in the picker looks right but is not a real selection | Accepts only a full `<code> <name>` selection | same |
| Numeric fields drop characters when typed key by key | Pastes the whole amount, then reads it back | `ErpBot.set_amount()` |
| The ERP happily saves the same document twice | Journal of entered documents works as a duplicate guard, so a re-run after a crash is safe | `Journal.already_entered()` |
| A long run can break in the middle | Each document is entered in steps saved to `progress.json` | `ErpBot._mark()` |
| A wrong posting is expensive to reverse | Every invoice is checked against the reference base **before** entry: contract, supplier, budget code, remaining contract balance across the whole batch, duplicates | `recon/precheck.py` |
| People also key documents in by hand | Evening check compares the bot journal with the ERP ledger: missing, duplicate, amount or code differences, manual entries; Excel report with problems highlighted | `recon/day_check.py` |
| You log in by hand (2FA, certificates) | `--cdp` attaches to a Chrome you already logged into | `erp_bot/run.py` |

## Run it

```bash
pip install -r requirements.txt
python -m playwright install chromium

python -m pytest -q                      # 31 tests: unit, end-to-end in a real browser, MCP

python app/server.py &                   # mock ERP on http://127.0.0.1:5055
python -m erp_bot.run data/batch_demo.json
python -m recon.day_check out/journal.csv ledger.csv day_check.xlsx   # ledger.csv from /export/ledger.csv
```

The demo batch has five invoices and is meant to show the safety net: two are entered; precheck blocks a wrong budget code, a contract that would go over its balance, and a duplicate. Run it again and nothing is entered twice.

## What the tests cover

- `test_precheck.py`: each precheck rule, including a contract balance that is fine per invoice but exceeded by the batch.
- `test_day_check.py`: every reconciliation status, cent rounding, and the Excel highlighting.
- `test_e2e_bot.py`: in a real browser, field ids really change between renders; the naive "type and press Enter" picks the wrong code (the trap is documented by a test); the bot corrects it; an unknown code fails loudly; the server's validation errors surface; a full batch run, a safe re-run, and an evening check that catches a manual entry.

Two of these tests failed on the first run and exposed real bugs in the bot: a bare typed code was accepted as a selection, and a duplicate in the batch blocked the first copy as well as the second. Both are fixed and stay covered.

## MCP server: letting an AI agent use the ERP without lying about the books

`mcp_server/` puts the same bot behind an [MCP](https://modelcontextprotocol.io) server, so an AI agent (Claude, ChatGPT, any MCP client) can work with a system that has no API.

The risk with an agent in accounting is not a crash. It is a quiet wrong answer: the agent says "posted" when nothing was saved, or says "failed", retries, and posts the invoice twice. Every guard below exists for one of those cases, and each has a test that drives the server through a real MCP client over stdio.

| Tool | Writes? | What it does |
|---|---|---|
| `list_contracts` | no | Contracts with supplier, allowed budget code and remaining balance after what is already in the ERP |
| `contract_balance` | no | Remaining balance and what is already entered for one contract |
| `precheck_invoices` | no | The precheck rules plus "already in the ERP ledger", for a whole batch |
| `day_check` | no | What this server entered vs. the ERP ledger: missing, duplicates, differences, manual entries |
| `enter_invoice` | **yes** | Two calls: a dry run that returns a one-time token, then the entry with that token |

| What could go wrong | How the server prevents it | Test |
|---|---|---|
| Agent writes without the user seeing it | Writing needs a token that only a dry run issues | `test_write_needs_the_token_from_a_dry_run` |
| User approves 1 250.40, agent enters 12 504.00 | The token is bound to the exact invoice; any change needs a new dry run | `test_token_is_bound_to_the_exact_invoice` |
| Form looked right, ERP stored something else | "saved" only after the document is read back from the ERP ledger with the right amount and code | `test_saved_is_read_back_from_the_ledger`, `test_wrong_value_in_erp_is_not_reported_as_saved` |
| ERP saved it but the response was lost (504) | On an error the ledger is checked; the document is found and recorded as saved, so the agent does not retry | `test_lost_response_is_not_reported_as_failure` |
| Retry or repeated call | Idempotent: a second call returns `already_entered` and writes nothing | `test_token_works_once_and_a_repeat_does_not_duplicate` |
| Invoice already keyed in by hand, or the journal was lost | The ERP ledger is checked too, not only the server's own journal | `test_manual_entry_in_erp_blocks_a_second_copy` |
| Wrong budget code, contract over its balance | Precheck runs before any token is issued; balance counts what is already in the ERP | `test_precheck_blocks_before_any_token`, `test_balance_counts_what_is_already_in_the_erp` |

Only `enter_invoice` is marked as writing (`readOnlyHint: false`, `idempotentHint: true`); writes run one at a time. To make the failure cases testable, the mock ERP can lose a response or store a wrong code on demand (`app.config["FAULT"]`). I checked that the tests have teeth: removing the ledger check after an error, or the value comparison after a save, makes the matching test fail.

A real session (the ERP was told to lose the response to the save):

```text
>>> enter_invoice {"invoice": {"contract": "C-101", "doc_no": "INV-7001", "amount": 1250.4, "budget_code": "6210.600", ...}}
{"status": "dry_run", "contract_remaining_after": 23749.6, "confirm_token": "sj9GFv3kVnEusBTp",
 "message": "Nothing was written. Show this to the user; to enter it, call again with the same invoice and confirm_token. ..."}

>>> enter_invoice {... same invoice ..., "confirm_token": "sj9GFv3kVnEusBTp"}
{"status": "saved", "erp_id": 1001,
 "verified": "read back from the ERP ledger: amount and budget code match",
 "note": "The ERP answered 'Error: Gateway timeout', but the document is in the ledger exactly once with the right values. Recorded as saved; do not retry."}

>>> enter_invoice {... same invoice ...}
{"status": "already_entered", "erp_id": 1001, "message": "This document was entered and verified earlier. Nothing was done."}
```

Run it against the mock ERP (`python app/server.py` first), for example from Claude Desktop:

```json
{
  "mcpServers": {
    "ledgerweb": {
      "command": "python",
      "args": ["-m", "mcp_server"],
      "cwd": "/path/to/web-erp-automation-showcase",
      "env": {"LEDGERWEB_URL": "http://127.0.0.1:5055"}
    }
  }
}
```

`LEDGERWEB_CDP` attaches to a Chrome you already logged into, as the batch runner does. In my real job the ERP holds public-sector financial data, so this server stays a demo: an agent there would need the employer's approval, an on-premise model and read-only tools first.

## Structure

```
app/          LedgerWeb mock ERP (Flask + plain JS), with switchable faults for tests
erp_bot/      Playwright bot, batch runner, journal
recon/        precheck before entry, evening reconciliation
mcp_server/   MCP server: four read tools, one guarded and verified write tool
tests/        pytest unit, end-to-end and MCP tests
data/         invented reference base and demo batch
```

## About me

Illia Baltin, QA engineer (7+ years, fintech and billing) with a Master's in finance. I test APIs, MCP servers and web apps, and automate spreadsheet and ERP routines. Available for freelance work on [Upwork](https://www.upwork.com/) and [Fiverr](https://www.fiverr.com/illiabaltin).

Need something like this for your own data? Fixed-price services on Fiverr:
- [Reconcile your bank statements and invoices in Excel or Google Sheets](https://www.fiverr.com/illiabaltin/reconcile-your-bank-statements-and-invoices-in-excel-or-google-sheets)
- [Test your website or Android app and report bugs with screenshots](https://www.fiverr.com/illiabaltin/test-your-website-or-android-app-and-report-bugs-with-screenshots)
