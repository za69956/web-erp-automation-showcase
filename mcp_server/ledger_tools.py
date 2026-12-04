"""What the MCP tools do, without the MCP layer, so it can be tested and reused.

The rule behind every write: the agent is told "saved" only after the document has been
read back from the ERP ledger with the right amount and budget code. An ERP error is not
taken at face value either: the ledger is checked, because a save can succeed while its
response is lost.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import secrets
import threading
import time
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

from erp_bot.bot import EntryError, ErpBot, Invoice
from erp_bot.journal import Journal
from recon.day_check import compare
from recon.precheck import load_reference, precheck

TOKEN_TTL_S = 600


class Refused(Exception):
    """The write did not happen, or its result cannot be trusted. Message is for the agent."""

    def __init__(self, status: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status = status
        self.details = details or {}

    def to_text(self) -> str:
        return json.dumps({"status": self.status, "message": str(self), **self.details}, ensure_ascii=False)


@dataclass
class Settings:
    base_url: str = "http://127.0.0.1:5055"
    reference: Path = Path("data/reference.csv")
    workdir: Path = Path("out")
    cdp_url: str | None = None

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            base_url=os.environ.get("LEDGERWEB_URL", cls.base_url),
            reference=Path(os.environ.get("LEDGERWEB_REFERENCE", cls.reference)),
            workdir=Path(os.environ.get("LEDGERWEB_WORKDIR", cls.workdir)),
            cdp_url=os.environ.get("LEDGERWEB_CDP") or None,
        )


@dataclass
class _Pending:
    digest: str
    expires: float


@dataclass
class LedgerTools:
    settings: Settings
    _pending: dict[str, _Pending] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.settings.workdir.mkdir(parents=True, exist_ok=True)
        self.journal = Journal(self.settings.workdir / "journal.csv")
        self._lock = threading.Lock()  # one write at a time: two parallel calls must not both pass the checks

    # ---------- reading ----------
    def ledger(self) -> list[dict]:
        """The ERP's own export: the source of truth for what was really saved."""
        with urllib.request.urlopen(self.settings.base_url.rstrip("/") + "/export/ledger.csv", timeout=10) as r:
            return list(csv.DictReader(io.StringIO(r.read().decode("utf-8"))))

    def _reference_live(self, ledger: list[dict]) -> dict[str, dict]:
        """Reference base with each contract's remaining balance reduced by what is already in the ERP."""
        ref = load_reference(self.settings.reference)
        for row in ledger:
            if row["contract"] in ref:
                ref[row["contract"]]["remaining"] -= float(row["amount"])
        return ref

    def list_contracts(self) -> list[dict]:
        ref = self._reference_live(self.ledger())
        return [{"contract": k, "supplier": v["supplier"], "budget_code": v["budget_code"],
                 "remaining": round(v["remaining"], 2)} for k, v in sorted(ref.items())]

    def contract_balance(self, contract: str) -> dict:
        ledger = self.ledger()
        ref = self._reference_live(ledger)
        if contract not in ref:
            raise Refused("unknown_contract", f"Contract {contract} is not in the reference base.")
        docs = [r for r in ledger if r["contract"] == contract]
        return {"contract": contract, "remaining": round(ref[contract]["remaining"], 2),
                "documents_in_erp": len(docs),
                "entered_in_erp": round(sum(float(r["amount"]) for r in docs), 2)}

    def precheck_batch(self, invoices: list[dict]) -> dict:
        ledger = self.ledger()
        findings = precheck(invoices, self._reference_live(ledger))
        in_erp = {(r["contract"], r["doc_no"]) for r in ledger}
        for i, inv in enumerate(invoices):
            if (inv["contract"], inv["doc_no"]) in in_erp:
                findings.append({"index": i, "doc": f'{inv["contract"]} / {inv["doc_no"]}',
                                 "problem": "already in the ERP ledger"})
        return {"safe_to_enter": not findings, "findings": sorted(findings, key=lambda f: f["index"])}

    def day_check(self) -> dict:
        rows = compare(self.journal.rows(), self.ledger())
        problems = [r for r in rows if r["status"] != "OK"]
        return {"checked": len(rows), "ok": len(rows) - len(problems), "problems": problems}

    # ---------- writing ----------
    @staticmethod
    def _digest(inv: Invoice) -> str:
        canon = json.dumps(asdict(inv), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(canon.encode("utf-8")).hexdigest()

    def _blockers(self, inv: Invoice, ledger: list[dict]) -> list[str]:
        return [f["problem"] for f in precheck([asdict(inv)], self._reference_live(ledger))]

    def _unverified_earlier(self, inv: Invoice) -> bool:
        return any(r["contract"] == inv.contract and r["doc_no"] == inv.doc_no and r["status"] == "unverified"
                   for r in self.journal.rows())

    def _matches(self, inv: Invoice, ledger: list[dict]) -> list[dict]:
        return [r for r in ledger if r["contract"] == inv.contract and r["doc_no"] == inv.doc_no]

    def enter_invoice(self, inv: Invoice, confirm_token: str | None = None) -> dict:
        """Without a token: a dry run that writes nothing and returns a one-time token.
        With the token from that dry run, for exactly the same invoice: enter it and verify it."""
        with self._lock:
            return self._enter(inv, confirm_token)

    def _enter(self, inv: Invoice, confirm_token: str | None) -> dict:
        ledger = self.ledger()
        tag = f"{inv.contract} / {inv.doc_no}"

        if self.journal.already_entered(inv.contract, inv.doc_no):
            erp = self._matches(inv, ledger)
            return {"status": "already_entered", "doc": tag,
                    "erp_id": int(erp[0]["id"]) if erp else None,
                    "message": "This document was entered and verified earlier. Nothing was done."}
        if self._unverified_earlier(inv):
            raise Refused("unverified_earlier", f"An earlier entry of {tag} could not be verified. "
                          "A person has to check it in the ERP first. Nothing was written.")
        if self._matches(inv, ledger):
            raise Refused("already_in_erp", f"{tag} is already in the ERP ledger but was not entered by this "
                          "server (manual entry?). Not entering it again.",
                          {"erp_ids": [int(r["id"]) for r in self._matches(inv, ledger)]})
        blockers = self._blockers(inv, ledger)
        if blockers:
            raise Refused("blocked", f"{tag} did not pass the precheck. Nothing was written.",
                          {"problems": blockers})

        digest = self._digest(inv)
        if confirm_token is None:
            self._sweep()
            token = secrets.token_urlsafe(12)
            self._pending[token] = _Pending(digest, time.time() + TOKEN_TTL_S)
            ref = self._reference_live(ledger)[inv.contract]
            return {"status": "dry_run", "doc": tag, "will_enter": asdict(inv),
                    "contract_remaining_after": round(ref["remaining"] - inv.amount, 2),
                    "confirm_token": token,
                    "message": "Nothing was written. Show this to the user; to enter it, call again with "
                               "the same invoice and confirm_token. The token works once, for 10 minutes."}

        pending = self._pending.pop(confirm_token, None)
        if pending is None or pending.expires < time.time():
            raise Refused("bad_token", "Unknown, used or expired confirm_token. Run a new dry run. Nothing was written.")
        if pending.digest != digest:
            raise Refused("token_mismatch", "The invoice differs from the one in the dry run. "
                          "Run a new dry run for these values. Nothing was written.")

        error = None
        try:
            self._with_bot(lambda bot: bot.enter_invoice(inv))
        except EntryError as e:
            error = str(e)
        return self._verify(inv, tag, error)

    def _verify(self, inv: Invoice, tag: str, error: str | None) -> dict:
        found = self._matches(inv, self.ledger())
        if not found:
            self.journal.add(inv, None, f"failed: {error or 'saved but not in the ledger'}")
            raise Refused("failed", f"{tag} is NOT in the ERP. Safe to retry after a new dry run.",
                          {"erp_error": error})
        if len(found) > 1:
            self.journal.add(inv, int(found[-1]["id"]), "unverified")
            raise Refused("unverified", f"{tag} is in the ERP {len(found)} times. Check by hand; do not retry.",
                          {"erp_ids": [int(r["id"]) for r in found]})
        row = found[0]
        diffs = []
        if abs(float(row["amount"]) - inv.amount) > 0.005:
            diffs.append(f'amount in ERP {row["amount"]}, expected {inv.amount:.2f}')
        if row["budget_code"] != inv.budget_code:
            diffs.append(f'budget code in ERP {row["budget_code"]}, expected {inv.budget_code}')
        if diffs:
            self.journal.add(inv, int(row["id"]), "unverified")
            raise Refused("unverified", f"{tag} was saved with wrong values. Fix it in the ERP by hand; do not retry.",
                          {"erp_id": int(row["id"]), "differences": diffs})
        self.journal.add(inv, int(row["id"]), "saved")
        result = {"status": "saved", "doc": tag, "erp_id": int(row["id"]),
                  "verified": "read back from the ERP ledger: amount and budget code match"}
        if error:
            result["note"] = (f"The ERP answered '{error}', but the document is in the ledger exactly once "
                              "with the right values. Recorded as saved; do not retry.")
        return result

    def _sweep(self) -> None:
        now = time.time()
        for t in [t for t, p in self._pending.items() if p.expires < now]:
            del self._pending[t]

    def _with_bot(self, action):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            if self.settings.cdp_url:
                browser = p.chromium.connect_over_cdp(self.settings.cdp_url)
                page = browser.contexts[0].new_page()
            else:
                browser = p.chromium.launch(headless=True, executable_path=os.environ.get("CHROME_PATH") or None)
                page = browser.new_page()
            page.set_default_timeout(10000)
            try:
                return action(ErpBot(page, self.settings.base_url))
            finally:
                page.close()
                if not self.settings.cdp_url:
                    browser.close()
