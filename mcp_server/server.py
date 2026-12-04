"""MCP server that gives an AI agent guarded access to LedgerWeb, a browser-only ERP with no API.

    python -m mcp_server            # stdio; settings from LEDGERWEB_URL, LEDGERWEB_REFERENCE, LEDGERWEB_WORKDIR

Four tools only read. The one tool that writes takes two calls: a dry run that returns a
one-time token, then the real entry with that token, which the server verifies against the
ERP ledger before it answers "saved".
"""
from __future__ import annotations

from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from erp_bot.bot import Invoice
from mcp_server.ledger_tools import LedgerTools, Refused, Settings

INSTRUCTIONS = """Tools for LedgerWeb, a web accounting system with no API.
Reading is safe. To enter an invoice: call enter_invoice WITHOUT confirm_token, show the
dry run to the user, and only after they agree call it again with the same invoice and the
confirm_token. Treat any error result as "not saved" unless it says otherwise; never retry
a result marked unverified."""

mcp = MCPServer("ledgerweb", instructions=INSTRUCTIONS, version="0.1.0")
_tools: LedgerTools | None = None

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)


def tools() -> LedgerTools:
    global _tools
    if _tools is None:
        _tools = LedgerTools(Settings.from_env())
    return _tools


class InvoiceIn(BaseModel):
    contract: str = Field(description="Contract number, e.g. C-101")
    doc_no: str = Field(description="Supplier's invoice number")
    date: str = Field(description="Invoice date, YYYY-MM-DD", pattern=r"^\d{4}-\d{2}-\d{2}$")
    amount: float = Field(gt=0, description="Amount with up to 2 decimals")
    budget_code: str = Field(description="Full budget code, e.g. 6210.600", pattern=r"^\d{4}\.\d{3}$")
    supplier: str = Field(default="", description="Supplier name; checked against the contract if given")

    def to_invoice(self) -> Invoice:
        return Invoice(contract=self.contract, doc_no=self.doc_no, date=self.date,
                       amount=round(self.amount, 2), budget_code=self.budget_code, supplier=self.supplier)


def _call(fn, *args):
    try:
        return fn(*args)
    except Refused as e:
        raise ToolError(e.to_text()) from None


@mcp.tool(annotations=READ, structured_output=True)
def list_contracts() -> list[dict[str, Any]]:
    """Contracts from the reference base with supplier, allowed budget code and the remaining
    balance after everything already in the ERP."""
    return _call(tools().list_contracts)


@mcp.tool(annotations=READ, structured_output=True)
def contract_balance(contract: str) -> dict[str, Any]:
    """Remaining balance of one contract and what is already entered against it in the ERP."""
    return _call(tools().contract_balance, contract)


@mcp.tool(annotations=READ, structured_output=True)
def precheck_invoices(invoices: list[InvoiceIn]) -> dict[str, Any]:
    """Check invoices against the reference base and the ERP ledger WITHOUT entering anything:
    contract, supplier, budget code, contract balance across the whole batch, duplicates."""
    return _call(tools().precheck_batch, [i.to_invoice().__dict__ for i in invoices])


@mcp.tool(annotations=READ, structured_output=True)
def day_check() -> dict[str, Any]:
    """Compare what this server entered with the ERP ledger: missing, duplicate, amount or code
    differences, and documents keyed in by hand."""
    return _call(tools().day_check)


@mcp.tool(structured_output=True, annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                      idempotent_hint=True, open_world_hint=False))
def enter_invoice(
    invoice: InvoiceIn,
    confirm_token: Annotated[str | None, Field(description="Token from the dry run. Leave empty for a dry run.")] = None,
) -> dict[str, Any]:
    """Enter one supplier invoice into the ERP.

    Call 1 (no confirm_token): dry run. Nothing is written; returns what would be entered and
    a one-time confirm_token. Call 2 (same invoice + token): enters it through the browser,
    then reads it back from the ERP ledger. "saved" is returned only if the ledger shows the
    document once with the right amount and budget code. Calling again for an entered
    document does nothing and returns "already_entered"."""
    return _call(tools().enter_invoice, invoice.to_invoice(), confirm_token)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
