"""Bounded stage orchestration, SQLite tools, and auditable mock payments."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .ingest import Invoice, ingest

STOCK = {"WidgetA": 15, "WidgetB": 10, "GadgetX": 5, "FakeItem": 0}
HIGH_VALUE_CENTS = 1_000_000
MAX_CRITIQUE_ROUNDS = 2
log = logging.getLogger("workbench")


def log_event(source, agent, event, **fields):
    """One JSON object per agent step on the `workbench` logger (stderr in the CLI)."""
    log.info(json.dumps({"source": source, "agent": agent, "event": event, **fields}, default=str))


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str
    detail: str


def text_key(s):
    return " ".join(re.findall(r"\w+", s.casefold()))


def item_key(s):
    # Normalize spacing/annotations, never fuzzy-match to a different SKU.
    return re.sub(r"\s+", "", s.split("(")[0]).casefold()


class SQLiteTools:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS inventory(item TEXT PRIMARY KEY, stock INTEGER NOT NULL CHECK(stock>=0));
                CREATE TABLE IF NOT EXISTS payments(
                    vendor_key TEXT, invoice_number TEXT, fingerprint TEXT NOT NULL,
                    amount_cents INTEGER NOT NULL CHECK(amount_cents>0), receipt TEXT NOT NULL,
                    PRIMARY KEY(vendor_key, invoice_number));
                CREATE TABLE IF NOT EXISTS audit(
                    id INTEGER PRIMARY KEY, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    source TEXT NOT NULL, result TEXT NOT NULL);
            """)
            db.executemany("INSERT OR IGNORE INTO inventory VALUES(?, ?)", STOCK.items())

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def inventory(self, db):
        return {item_key(name): (name, stock) for name, stock in db.execute("SELECT item,stock FROM inventory")}

    @staticmethod
    def prior_payment(db, identity):
        return db.execute("SELECT fingerprint,receipt FROM payments WHERE vendor_key=? AND invoice_number=?", identity).fetchone()

    @staticmethod
    def mock_pay(db, identity, digest, amount):
        # No external calls. Unique key is also enforced on the ledger table.
        receipt = "SIM-" + hashlib.sha256(json.dumps([*identity, digest]).encode()).hexdigest()[:14].upper()
        db.execute("INSERT INTO payments VALUES (?, ?, ?, ?, ?)", (*identity, digest, amount, receipt))
        return receipt


def validate(invoice: Invoice, inventory):
    findings = []
    def flag(code, detail, severity="block"):
        findings.append(Finding(code, severity, detail))
    for name in ("number", "vendor", "issued", "due"):
        if not getattr(invoice, name):
            flag("missing_" + name, f"Missing or invalid {name}.")
    if invoice.issued and invoice.due and invoice.due < invoice.issued:
        flag("date_order", "Due date precedes invoice date.")
    if invoice.currency != "USD":
        flag("foreign_currency", f"{invoice.currency} is outside the USD-only mock payment policy.", "review")
    if not invoice.total or invoice.total <= 0:
        flag("invalid_total", "Invoice total must be positive and readable.")
    if min(invoice.tax, invoice.shipping) < 0:
        flag("negative_adjustment", "Negative adjustments require a credit memo.")
    if not invoice.lines:
        flag("missing_items", "No readable line items.")
    quantities = Counter()
    arithmetic_known = True
    sum_lines = 0
    for i, row in enumerate(invoice.lines, 1):
        key = item_key(row.item)
        if row.quantity is None or row.quantity <= 0 or row.price is None or row.price <= 0:
            flag("invalid_line", f"Line {i}: {row.item or '(missing SKU)'} requires positive quantity and unit price.")
            arithmetic_known = False
        else:
            quantities[key] += row.quantity
            calc = row.quantity * row.price
            sum_lines += calc
            if row.amount is not None and calc != row.amount:
                flag("line_total_mismatch", f"Line {i} does not reconcile to quantity × unit price.")
    for key, qty in quantities.items():
        if key not in inventory:
            flag("unknown_item", f"{next(row.item for row in invoice.lines if item_key(row.item)==key)} is not in the inventory.")
        else:
            name, stock = inventory[key]
            if not stock:
                flag("out_of_stock", f"{name} has no available stock.")
            elif qty > stock:
                flag("stock_exceeded", f"{name}: requested {qty}, available {stock}.")
    if arithmetic_known and invoice.lines:
        if invoice.subtotal is not None and invoice.subtotal != sum_lines:
            flag("subtotal_mismatch", f"Line items add to {sum_lines}¢, not {invoice.subtotal}¢.")
        if invoice.total is not None and sum_lines + invoice.tax + invoice.shipping != invoice.total:
            flag("total_mismatch", "Line items, tax and shipping do not reconcile to the invoice total.")
    for warning in invoice.warnings:
        flag("document_risk", warning, "review")
    return findings


def fingerprint(invoice):
    # Ignore presentation/format and optional printed subtotals; reconcile those separately.
    fields = [invoice.currency, invoice.issued, invoice.due, invoice.total, invoice.tax, invoice.shipping,
              sorted((item_key(x.item), x.quantity or 0, x.price or 0) for x in invoice.lines)]
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


def policy_flags(invoice, prior=False):
    flags = []
    if prior or invoice.revision:
        flags.append(Finding("revision", "review", "Changed or explicitly revised invoice must be reconciled against the PO and prior payment."))
    if invoice.total is not None and invoice.total > HIGH_VALUE_CENTS:
        flags.append(Finding("high_value", "review", f"Above {'$' if invoice.currency == 'USD' else invoice.currency + ' '}10,000: request independent PO and authorized VP review."))
    return flags


def policy_disposition(findings):
    if any(f.severity == "block" for f in findings):
        return "reject"
    return "human_review" if findings else "eligible_for_mock_payment"


def offline_critique(invoice, findings, inventory_rows):
    """Rule-based VP critic used when no model is configured.

    It re-derives the decision with its own arithmetic and its own inventory query instead of
    trusting the validator, then compares. It can only add a hold; it can never clear an invoice.
    """
    draft = policy_disposition(findings)
    codes = {f.code for f in findings}
    checks, concerns = [], []
    if inventory_rows is None:
        return {"source": "offline rule-based critic", "status": "unavailable", "recommendation": "hold",
                "reason": "Critic had no inventory tool to recheck against.", "checks": []}
    stock = {}
    for name, qty in inventory_rows:
        stock[re.sub(r"[^0-9a-z]", "", name.casefold())] = (name, qty)
    requested = Counter()
    line_sum = 0
    for row in invoice.lines:
        if row.quantity and row.price and row.quantity > 0 and row.price > 0:
            requested[re.sub(r"[^0-9a-z]", "", row.item.split("(")[0].casefold())] += row.quantity
            line_sum += row.quantity * row.price
    for key, qty in requested.items():
        name, available = stock.get(key, (key, None))
        if available is None:
            if "unknown_item" not in codes:
                concerns.append(f"{name} is not in inventory but the draft has no unknown-item finding.")
        elif qty > available and not codes & {"stock_exceeded", "out_of_stock"}:
            concerns.append(f"{name}: {qty} requested vs {available} available, not reflected in the draft.")
    checks.append(f"Re-queried inventory for {len(requested)} SKU(s) with aggregated quantities.")
    if invoice.total is not None and invoice.lines:
        expected = line_sum + invoice.tax + invoice.shipping
        checks.append(f"Recomputed total {expected / 100:,.2f} vs stated {invoice.total / 100:,.2f}.")
        if expected != invoice.total and not codes & {"total_mismatch", "invalid_line"}:
            concerns.append("Recomputed total differs from the stated total, but the draft does not flag it.")
    if invoice.total is not None and invoice.total > HIGH_VALUE_CENTS:
        checks.append("Amount is above the 10,000 VP threshold.")
        if "high_value" not in codes:
            concerns.append("Amount is above the VP threshold without a high-value review flag.")
    if invoice.revision and "revision" not in codes:
        concerns.append("Invoice is marked as a revision but the draft does not hold it.")
    if draft == "eligible_for_mock_payment" and invoice.warnings:
        concerns.append("Document-level warnings exist on an invoice the draft would pay.")
    if concerns:
        return {"source": "offline rule-based critic", "status": "rule_based_recheck", "recommendation": "hold",
                "reason": " ".join(concerns)[:400], "checks": checks}
    return {"source": "offline rule-based critic", "status": "rule_based_recheck", "recommendation": "no_change",
            "reason": f"Independent recheck agrees with the draft ({draft.replace('_', ' ')}).", "checks": checks}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class VPReasoner:
    """Optional one-turn critique over verified structure; no document text or payment tool."""
    def __init__(self, mode="offline"):
        if mode not in {"offline", "ollama", "grok"}:
            raise ValueError("Unknown reviewer.")
        self.mode = mode
        self.tools = None

    def bind(self, tools):
        """Give the critic its own read-only inventory tool, independent of the validator's snapshot."""
        self.tools = tools

    def inventory_rows(self):
        if self.tools is None:
            return None
        with closing(self.tools.connect()) as db:
            return list(db.execute("SELECT item, stock FROM inventory"))

    def critique(self, invoice, findings):
        if self.mode == "offline":
            return offline_critique(invoice, findings, self.inventory_rows())
        if self.mode == "grok":
            token = os.environ.get("XAI_API_KEY")
            if not token:
                raise ValueError("XAI_API_KEY is not configured.")
            endpoint = "https://api.x.ai/v1/chat/completions"
            model = os.environ.get("XAI_MODEL", "grok-3")
            headers = {"Authorization": "Bearer " + token}
        else:
            endpoint = "http://127.0.0.1:11434/v1/chat/completions"
            model = os.environ.get("OLLAMA_MODEL", "qwen2.5:1.5b-instruct")
            headers = {}
        payload = {"model": model, "temperature": 0, "max_tokens": 240,
                   "messages": [
                       {"role": "system", "content": (
                           "You are a second reviewer, not a payment approver. Critique the draft disposition from only "
                           "the supplied facts. The flags are calculated by code; do not redo arithmetic or say any listed finding is absent. A block means reject; a review flag means human review. Do not change "
                           "either disposition or invent facts. Recommend hold only if further review is needed; "
                           "otherwise recommend no_change. For a clean case within the threshold, use no_change. "
                           "Return a JSON object with recommendation (hold or no_change) and a brief nonempty reason."
                       )},
                       {"role": "user", "content": json.dumps({
                           "currency": invoice.currency,
                           "line_count": len(invoice.lines), "revision_present": bool(invoice.revision),
                           "draft_disposition": policy_disposition(findings),
                           "findings": [{"code": f.code, "severity": f.severity} for f in findings],
                           "above_high_value_threshold": any(f.code == "high_value" for f in findings),
                       })}],
                   "response_format": {"type": "json_object"}}
        request = Request(endpoint, data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json", **headers}, method="POST")
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=18) as response:
            wrapper = json.loads(response.read(100_000))
        reply = json.loads(wrapper["choices"][0]["message"]["content"])
        if (not isinstance(reply, dict) or reply.get("recommendation") not in {"hold", "no_change"}
                or not isinstance(reply.get("reason"), str) or not reply["reason"].strip()):
            raise ValueError("Unexpected model output.")
        return {"source": self.mode, "model": model, "status": "validated_output",
                "recommendation": reply["recommendation"], "reason": reply["reason"].strip()[:400]}


class InvoiceFlow:
    """Orchestrates four agents over one shared invoice state.

    IngestionAgent -> ValidationAgent (SQLite inventory tool) -> VPApprovalAgent (policy draft plus a
    bounded critique loop) -> PaymentAgent (mock ledger). Each step is traced in the result and logged.
    """
    def __init__(self, db_path, reasoner=None):
        self.tools = SQLiteTools(db_path)
        self.reasoner = reasoner or VPReasoner()
        if hasattr(self.reasoner, "bind"):
            self.reasoner.bind(self.tools)

    def _critique_loop(self, source, invoice, findings):
        """Draft -> critique -> revise, until the critic stops asking for a hold (at most 2 rounds)."""
        rounds, working = [], list(findings)
        for number in range(1, MAX_CRITIQUE_ROUNDS + 1):
            started = time.perf_counter()
            try:
                critique = self.reasoner.critique(invoice, working)
            except Exception as ex:
                critique = {"source": self.reasoner.mode, "status": "unavailable", "recommendation": "hold",
                            "reason": "Reviewer unavailable or returned invalid output. Routed to manual review."}
                log_event(source, "VPApprovalAgent", "critique_error", round=number, error=type(ex).__name__)
            draft = policy_disposition(working)
            rounds.append({"round": number, "draft_disposition": draft, **critique})
            log_event(source, "VPApprovalAgent", "critique", round=number, draft=draft,
                      recommendation=critique.get("recommendation"), status=critique.get("status"),
                      ms=round((time.perf_counter() - started) * 1000, 1))
            if critique.get("recommendation") != "hold" or critique.get("status") == "unavailable":
                break
            if draft == "reject":
                break  # A hold cannot make a rejection any stricter.
            # Revise: apply the hold and ask the critic whether the revised disposition is sound.
            working = working + [Finding("reviewer_hold", "review", "Critic requested a human check.")]
        return rounds

    def run(self, path):
        path = Path(path)
        source = path.name
        result = {"source": source, "invoice": None, "findings": [], "timeline": [], "receipt": None}
        trace = result["timeline"]
        started = time.perf_counter()
        try:
            invoice = ingest(path)
        except Exception as ex:
            # Record domain-facing diagnostics, not tracebacks or filesystem paths.
            detail = str(ex) if type(ex) is ValueError else type(ex).__name__
            result.update(outcome="REVIEW", findings=[asdict(Finding("ingest_error", "review", detail[:400]))])
            trace.append({"stage": "ingest", "agent": "IngestionAgent", "status": "needs review"})
            log_event(source, "IngestionAgent", "ingest_error", detail=detail[:200])
            with closing(self.tools.connect()) as db, db:
                self._audit(db, result)
            log_event(source, "InvoiceFlow", "done", outcome="REVIEW")
            return result
        result["invoice"] = asdict(invoice)
        trace.append({"stage": "ingest", "agent": "IngestionAgent", "status": "parsed",
                      "format": path.suffix.lower(), "corrections": invoice.evidence})
        log_event(source, "IngestionAgent", "parsed", invoice=invoice.number, lines=len(invoice.lines),
                  corrections=len(invoice.evidence), warnings=len(invoice.warnings),
                  ms=round((time.perf_counter() - started) * 1000, 1))

        identity = (text_key(invoice.vendor), invoice.number)
        digest = fingerprint(invoice)
        # Advisory inference happens before opening a write transaction and is never an authorization.
        with closing(self.tools.connect()) as db:
            advisory_findings = validate(invoice, self.tools.inventory(db))
            advisory_prior = self.tools.prior_payment(db, identity)
        log_event(source, "ValidationAgent", "draft_validated", tool="sqlite.inventory",
                  findings=[f.code for f in advisory_findings])
        advisory_findings.extend(policy_flags(invoice, bool(advisory_prior and advisory_prior[0] != digest)))
        if advisory_prior and advisory_prior[0] == digest:
            advisory_findings.append(Finding("duplicate", "review", "Existing receipt; never pay twice."))
        rounds = self._critique_loop(source, invoice, advisory_findings)
        held = next((r for r in rounds if r.get("recommendation") == "hold"), None)
        critique = held or rounds[-1]

        with closing(self.tools.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            findings = validate(invoice, self.tools.inventory(db))
            trace.append({"stage": "inventory", "agent": "ValidationAgent", "tool": "SQLite inventory lookup",
                          "findings": len(findings)})
            log_event(source, "ValidationAgent", "revalidated_under_lock", tool="sqlite.inventory",
                      findings=[f.code for f in findings])
            prior = self.tools.prior_payment(db, identity)
            if prior and prior[0] == digest and not any(f.severity == "block" for f in findings):
                findings.append(Finding("duplicate", "review", "Equivalent invoice already has a mock receipt; no second payment."))
                result.update(outcome="DUPLICATE", receipt=prior[1])
            else:
                findings.extend(policy_flags(invoice, bool(prior)))
                if held:
                    detail = ("Reviewer unavailable or returned invalid output."
                              if held.get("status") == "unavailable"
                              else "Reviewer recommends a human check: " + held.get("reason", "")[:300])
                    findings.append(Finding("reviewer_hold", "review", detail))
                if any(f.severity == "block" for f in findings):
                    result["outcome"] = "REJECTED"
                elif findings:
                    result["outcome"] = "REVIEW"
                else:
                    assert invoice.total is not None
                    result["receipt"] = self.tools.mock_pay(db, identity, digest, invoice.total)
                    result["outcome"] = "SIMULATED_PAID"
            trace.append({"stage": "vp_review", "agent": "VPApprovalAgent", "status": result["outcome"],
                          "draft_disposition": policy_disposition(advisory_findings), "critique": critique,
                          "critique_rounds": rounds})
            log_event(source, "VPApprovalAgent", "decision", outcome=result["outcome"], rounds=len(rounds))
            paid = result["outcome"] == "SIMULATED_PAID"
            trace.append({"stage": "payment", "agent": "PaymentAgent", "tool": "SQLite mock ledger",
                          "status": "simulated" if paid else "not called"})
            log_event(source, "PaymentAgent", "mock_payment" if paid else "skipped",
                      receipt=result["receipt"], amount_cents=invoice.total if paid else None)
            result["findings"] = [asdict(f) for f in findings]
            self._audit(db, result)
        log_event(source, "InvoiceFlow", "done", outcome=result["outcome"],
                  ms=round((time.perf_counter() - started) * 1000, 1))
        return result

    @staticmethod
    def _audit(db, result):
        db.execute("INSERT INTO audit(source,result) VALUES (?,?)", (result["source"], json.dumps(result, ensure_ascii=False)))

    def history(self, limit=100):
        with closing(self.tools.connect()) as db:
            return [json.loads(raw) for (raw,) in db.execute("SELECT result FROM audit ORDER BY id DESC LIMIT ?", (limit,))]
