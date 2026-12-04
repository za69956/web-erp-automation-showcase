"""The MCP server, driven by a real MCP client over stdio, the way an agent uses it.

Each test checks one way an agent could be told something false about the ledger.
The mock ERP runs in this process, so tests can look at what it really holds.
"""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parents[1]

INV = {"contract": "C-101", "doc_no": "INV-7001", "date": "2026-11-20", "amount": 1250.40,
       "budget_code": "6210.600", "supplier": "Northwind Building Supply"}


@pytest.fixture()
def ledger(erp, tmp_path):
    app, base = erp
    app.config["DOCS"].clear()
    app.config["FAULT"] = None
    return app, base, tmp_path


def run(base, workdir, steps):
    """Start the MCP server, run `steps(call, session)` in one session, return its result."""
    async def go():
        env = {**os.environ, "LEDGERWEB_URL": base, "LEDGERWEB_WORKDIR": str(workdir),
               "LEDGERWEB_REFERENCE": str(ROOT / "data/reference.csv"), "PYTHONPATH": str(ROOT)}
        params = StdioServerParameters(command=sys.executable, args=["-m", "mcp_server"], env=env, cwd=str(ROOT))
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()

                async def call(name, args=None):
                    res = await s.call_tool(name, args or {})
                    if res.is_error:  # text is "Error executing tool ...: {json}"
                        text = res.content[0].text
                        return "error", json.loads(text[text.index("{"):])
                    return "ok", res.structured_content
                return await steps(call, s)
    return asyncio.run(go())


def docs(app, doc_no=INV["doc_no"]):
    return [d for d in app.config["DOCS"] if d["doc_no"] == doc_no]


def test_only_enter_invoice_can_write(ledger):
    _, base, wd = ledger

    async def steps(call, s):
        return {t.name: t.annotations for t in (await s.list_tools()).tools}
    tools = run(base, wd, steps)
    assert set(tools) == {"list_contracts", "contract_balance", "precheck_invoices", "day_check", "enter_invoice"}
    writers = [n for n, a in tools.items() if not a.read_only_hint]
    assert writers == ["enter_invoice"]
    assert tools["enter_invoice"].idempotent_hint is True


def test_dry_run_writes_nothing(ledger):
    app, base, wd = ledger

    async def steps(call, s):
        return await call("enter_invoice", {"invoice": INV})
    kind, res = run(base, wd, steps)
    assert kind == "ok" and res["status"] == "dry_run" and res["confirm_token"]
    assert res["contract_remaining_after"] == 25000.00 - 1250.40
    assert app.config["DOCS"] == []


def test_write_needs_the_token_from_a_dry_run(ledger):
    app, base, wd = ledger

    async def steps(call, s):
        return await call("enter_invoice", {"invoice": INV, "confirm_token": "made-up"})
    kind, res = run(base, wd, steps)
    assert (kind, res["status"]) == ("error", "bad_token")
    assert app.config["DOCS"] == []


def test_token_is_bound_to_the_exact_invoice(ledger):
    """The user approved 1250.40; the agent must not reuse that approval for another amount."""
    app, base, wd = ledger

    async def steps(call, s):
        _, dry = await call("enter_invoice", {"invoice": INV})
        return await call("enter_invoice", {"invoice": {**INV, "amount": 12504.00}, "confirm_token": dry["confirm_token"]})
    kind, res = run(base, wd, steps)
    assert (kind, res["status"]) == ("error", "token_mismatch")
    assert app.config["DOCS"] == []


def test_saved_is_read_back_from_the_ledger(ledger):
    """Code 6210.600 sits behind the picker trap (typing 6210 picks 6100.120); the ledger must show 6210.600."""
    app, base, wd = ledger

    async def steps(call, s):
        _, dry = await call("enter_invoice", {"invoice": INV})
        return await call("enter_invoice", {"invoice": INV, "confirm_token": dry["confirm_token"]})
    kind, res = run(base, wd, steps)
    assert kind == "ok" and res["status"] == "saved"
    [doc] = docs(app)
    assert (res["erp_id"], doc["budget_code"], doc["amount"]) == (doc["id"], "6210.600", 1250.40)


def test_token_works_once_and_a_repeat_does_not_duplicate(ledger):
    app, base, wd = ledger

    async def steps(call, s):
        _, dry = await call("enter_invoice", {"invoice": INV})
        await call("enter_invoice", {"invoice": INV, "confirm_token": dry["confirm_token"]})
        reuse = await call("enter_invoice", {"invoice": INV, "confirm_token": dry["confirm_token"]})
        again = await call("enter_invoice", {"invoice": INV})
        return reuse, again
    reuse, again = run(base, wd, steps)
    assert reuse[1]["status"] == "already_entered"
    assert again[1]["status"] == "already_entered"
    assert len(docs(app)) == 1


def test_lost_response_is_not_reported_as_failure(ledger):
    """The ERP saves but answers 504. Saying "failed" would make the agent retry and post twice."""
    app, base, wd = ledger
    app.config["FAULT"] = "lost_response"

    async def steps(call, s):
        _, dry = await call("enter_invoice", {"invoice": INV})
        first = await call("enter_invoice", {"invoice": INV, "confirm_token": dry["confirm_token"]})
        retry = await call("enter_invoice", {"invoice": INV})
        return first, retry
    first, retry = run(base, wd, steps)
    assert first[0] == "ok" and first[1]["status"] == "saved" and "Gateway timeout" in first[1]["note"]
    assert retry[1]["status"] == "already_entered"
    assert len(docs(app)) == 1


def test_wrong_value_in_erp_is_not_reported_as_saved(ledger):
    """The form showed the right code, the ERP stored another one: the agent must hear that."""
    app, base, wd = ledger
    app.config["FAULT"] = "wrong_code"

    async def steps(call, s):
        _, dry = await call("enter_invoice", {"invoice": INV})
        first = await call("enter_invoice", {"invoice": INV, "confirm_token": dry["confirm_token"]})
        app.config["FAULT"] = None
        retry = await call("enter_invoice", {"invoice": INV})
        return first, retry
    first, retry = run(base, wd, steps)
    assert first[0] == "error" and first[1]["status"] == "unverified"
    assert "budget code in ERP" in first[1]["differences"][0]
    assert retry[1]["status"] == "unverified_earlier"
    assert len(docs(app)) == 1


def test_manual_entry_in_erp_blocks_a_second_copy(ledger):
    """Someone keyed the invoice in by hand, or a crash lost the journal: the ledger still knows."""
    app, base, wd = ledger
    app.config["DOCS"].append({"id": 900, "contract": "C-101", "doc_no": INV["doc_no"], "date": INV["date"],
                               "supplier": "", "amount": INV["amount"], "budget_code": "6210.600", "saved_on": ""})

    async def steps(call, s):
        return await call("enter_invoice", {"invoice": INV})
    kind, res = run(base, wd, steps)
    assert (kind, res["status"], res["erp_ids"]) == ("error", "already_in_erp", [900])
    assert len(docs(app)) == 1


def test_precheck_blocks_before_any_token(ledger):
    app, base, wd = ledger
    over = {**INV, "contract": "C-102", "doc_no": "INV-7002", "amount": 4620.00}   # C-102 has 4000 left
    wrong_code = {**INV, "doc_no": "INV-7003", "budget_code": "6240.400"}

    async def steps(call, s):
        return await call("enter_invoice", {"invoice": over}), await call("enter_invoice", {"invoice": wrong_code})
    a, b = run(base, wd, steps)
    assert a[1]["status"] == "blocked" and "balance exceeded" in a[1]["problems"][0]
    assert b[1]["status"] == "blocked" and "not allowed" in b[1]["problems"][0]
    assert app.config["DOCS"] == []


def test_balance_counts_what_is_already_in_the_erp(ledger):
    app, base, wd = ledger

    async def steps(call, s):
        _, dry = await call("enter_invoice", {"invoice": INV})
        await call("enter_invoice", {"invoice": INV, "confirm_token": dry["confirm_token"]})
        bal = await call("contract_balance", {"contract": "C-101"})
        batch = await call("precheck_invoices", {"invoices": [
            {**INV, "doc_no": "INV-7004", "amount": 23000.00},      # 23 000 > 25 000 - 1 250.40 left
            INV,                                                    # already in the ERP
        ]})
        return bal, batch
    bal, batch = run(base, wd, steps)
    assert bal[1] == {"contract": "C-101", "remaining": 23749.60, "documents_in_erp": 1, "entered_in_erp": 1250.40}
    problems = [f["problem"] for f in batch[1]["findings"]]
    assert batch[1]["safe_to_enter"] is False
    assert any("balance exceeded" in p for p in problems) and "already in the ERP ledger" in problems


def test_day_check_finds_a_manual_entry(ledger):
    app, base, wd = ledger

    async def steps(call, s):
        _, dry = await call("enter_invoice", {"invoice": INV})
        await call("enter_invoice", {"invoice": INV, "confirm_token": dry["confirm_token"]})
        app.config["DOCS"].append({"id": 901, "contract": "C-205", "doc_no": "SV-9", "date": "2026-11-21",
                                   "supplier": "", "amount": 10.0, "budget_code": "6260.480", "saved_on": ""})
        return await call("day_check")
    kind, res = run(base, wd, steps)
    assert (res["checked"], res["ok"]) == (2, 1)
    assert res["problems"][0]["status"].startswith("In ERP, not in journal")


def test_bad_input_is_rejected_by_the_schema(ledger):
    app, base, wd = ledger

    async def steps(call, s):
        res = await s.call_tool("enter_invoice", {"invoice": {**INV, "amount": -5, "budget_code": "6210"}})
        return res.is_error, res.content[0].text
    is_error, text = run(base, wd, steps)
    assert is_error and "amount" in text and "budget_code" in text
    assert app.config["DOCS"] == []
