import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from workbench.flow import Finding, InvoiceFlow, VPReasoner, offline_critique
from workbench.ingest import ingest
from workbench.web import make_server


def synthetic(number="INV-77", **overrides):
    return {
        "invoice_number": number, "vendor": "Test parts", "date": "2026-01-01",
        "due_date": "2026-02-01", "total": 450,
        "line_items": [{"item": "WidgetA", "quantity": 3, "unit_price": 150}],
        **overrides,
    }


class WorkbenchTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "test.sqlite"
        self.flow = InvoiceFlow(self.db)

    def invoice(self, data, name="invoice.json"):
        path = self.root / name
        path.write_text(json.dumps(data))
        return path

    def inspect(self, table):
        with sqlite3.connect(self.db) as conn:
            return conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]

    def test_paid_and_idempotent_after_restart(self):
        file = self.invoice(synthetic())
        paid = self.flow.run(file)
        replay = InvoiceFlow(self.db).run(file)
        self.assertEqual(paid["outcome"], "SIMULATED_PAID")
        self.assertEqual(replay["outcome"], "DUPLICATE")
        self.assertEqual(paid["receipt"], replay["receipt"])
        self.assertEqual(self.inspect("payments"), 1)
        self.assertEqual(self.inspect("audit"), 2)

    def test_race_creates_only_one_receipt(self):
        file = self.invoice(synthetic())
        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(lambda _: self.flow.run(file)["outcome"], range(12)))
        self.assertEqual(outcomes.count("SIMULATED_PAID"), 1)
        self.assertEqual(outcomes.count("DUPLICATE"), 11)
        self.assertEqual(self.inspect("payments"), 1)

    def test_revised_invoice_stays_on_hold(self):
        self.flow.run(self.invoice(synthetic()))
        adjusted = synthetic(total=600, line_items=[{"item":"WidgetA","quantity":4,"unit_price":150}])
        r = self.flow.run(self.invoice(adjusted))
        self.assertEqual(r["outcome"], "REVIEW")
        self.assertIn("revision", [f["code"] for f in r["findings"]])
        self.assertEqual(self.inspect("payments"), 1)

    def test_first_seen_revision_does_not_pay(self):
        r = self.flow.run(self.invoice(synthetic(revision="R1")))
        self.assertEqual(r["outcome"], "REVIEW")
        self.assertEqual(self.inspect("payments"), 0)

    def test_aggregate_stock_across_lines(self):
        r = self.flow.run(self.invoice(synthetic(total=16, line_items=[
            {"item":"Widget A","quantity":8,"unit_price":1},
            {"item":"WidgetA (expedited)","quantity":8,"unit_price":1},
        ])))
        self.assertEqual(r["outcome"], "REJECTED")
        self.assertIn("stock_exceeded", [f["code"] for f in r["findings"]])

    def test_math_error_and_negative_line_fail_closed(self):
        r = self.flow.run(self.invoice(synthetic(total=451)))
        self.assertIn("total_mismatch", [f["code"] for f in r["findings"]])
        r = self.flow.run(self.invoice(synthetic(line_items=[{"item":"WidgetA","quantity":-3,"unit_price":150}])))
        self.assertIn("invalid_line", [f["code"] for f in r["findings"]])
        self.assertEqual(self.inspect("payments"), 0)

    def test_threshold_is_strictly_over_10k(self):
        for number, amount, wanted in [("INV-70",10000,"SIMULATED_PAID"),("INV-71",10000.01,"REVIEW")]:
            r = self.flow.run(self.invoice(synthetic(number,total=amount,line_items=[{"item":"WidgetA","quantity":1,"unit_price":amount}])))
            self.assertEqual(r["outcome"], wanted)

    def test_unknown_items_and_currency(self):
        r = self.flow.run(self.invoice(synthetic(currency="EUR")))
        self.assertEqual(r["outcome"], "REVIEW")
        self.assertIn("foreign_currency", [f["code"] for f in r["findings"]])
        r = self.flow.run(self.invoice(synthetic(line_items=[{"item":"WidgetC","quantity":3,"unit_price":150}])))
        self.assertIn("unknown_item", [f["code"] for f in r["findings"]])

    def test_bad_file_is_audited(self):
        p = self.root / "bad.json"
        p.write_text("{ corrupt")
        r = self.flow.run(p)
        self.assertEqual(r["outcome"], "REVIEW")
        self.assertEqual(self.inspect("audit"), 1)

    def test_model_cannot_override_deterministic_rules(self):
        class UnreliableReviewer:
            mode = "test"
            def critique(self, invoice, findings):
                return {"source":"test","recommendation":"no_change","reason":"Would approve"}
        flow = InvoiceFlow(self.db, UnreliableReviewer())
        r = flow.run(self.invoice(synthetic(total=25)))
        self.assertEqual(r["outcome"], "REJECTED")
        self.assertFalse(r["receipt"])

    def test_grok_adapter_minimizes_data_and_can_hold(self):
        reply = json.dumps({"choices":[{"message":{"content":json.dumps({"recommendation":"hold","reason":"Check policy"})}}]}).encode()
        doc = ingest(self.invoice(synthetic(vendor="NEVER_SEND_THIS")))
        with patch.dict("os.environ", {"XAI_API_KEY": "synthetic-test-only"}), patch("workbench.flow.build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(reply)
            response = VPReasoner("grok").critique(doc, [])
            request = opener.return_value.open.call_args.args[0]
            self.assertNotIn(b"NEVER_SEND_THIS", request.data)
            self.assertEqual(request.full_url, "https://api.x.ai/v1/chat/completions")
        self.assertEqual(response["recommendation"], "hold")
        self.assertEqual(response["status"], "validated_output")
        self.assertEqual(json.loads(json.loads(request.data)["messages"][1]["content"])["draft_disposition"], "eligible_for_mock_payment")

    def test_reviewer_gets_draft_decision_and_revision(self):
        class ReviewRecorder:
            mode = "test"
            def __init__(self):
                self.attention = []
            def critique(self, invoice, findings):
                self.attention.append([f.code for f in findings])
                return {"source":"test","recommendation":"no_change","reason":"No further flags."}
        reviewer = ReviewRecorder()
        flow = InvoiceFlow(self.db, reviewer)
        flow.run(self.invoice(synthetic()))
        changed = synthetic(total=600, line_items=[{"item":"WidgetA","quantity":4,"unit_price":150}])
        result = flow.run(self.invoice(changed))
        vp = next(stage for stage in result["timeline"] if stage["stage"] == "vp_review")
        self.assertEqual(vp["draft_disposition"], "human_review")
        self.assertIn("revision", reviewer.attention[1])
        self.assertIsNone(result["receipt"])

    def test_blank_model_reason_is_unavailable_not_a_validated_critique(self):
        reply = json.dumps({"choices":[{"message":{"content":json.dumps({"recommendation":"no_change","reason":" "})}}]}).encode()
        with patch("workbench.flow.build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(reply)
            r = InvoiceFlow(self.db, VPReasoner("ollama")).run(self.invoice(synthetic()))
        vp = next(stage for stage in r["timeline"] if stage["stage"] == "vp_review")
        self.assertEqual(vp["critique"]["status"], "unavailable")
        self.assertEqual(r["outcome"], "REVIEW")
        self.assertEqual(self.inspect("payments"), 0)

    def test_inference_failure_never_pays(self):
        flow = InvoiceFlow(self.db, VPReasoner("ollama"))
        with patch("workbench.flow.build_opener", side_effect=OSError("offline")):
            r = flow.run(self.invoice(synthetic()))
        self.assertEqual(r["outcome"], "REVIEW")
        self.assertEqual(self.inspect("payments"), 0)

    def test_offline_critic_rechecks_independently(self):
        doc = ingest(self.invoice(synthetic(total=3000, line_items=[{"item":"GadgetX","quantity":4,"unit_price":750}])))
        rows = [("GadgetX", 2)]
        # A validator that missed the stock problem: the critic must catch it and ask for a hold.
        held = offline_critique(doc, [], rows)
        self.assertEqual(held["recommendation"], "hold")
        self.assertIn("4 requested vs 2 available", held["reason"])
        agreed = offline_critique(doc, [Finding("stock_exceeded", "block", "x")], rows)
        self.assertEqual(agreed["recommendation"], "no_change")
        self.assertTrue(any("Recomputed total" in c for c in agreed["checks"]))
        self.assertEqual(offline_critique(doc, [], None)["recommendation"], "hold")

    def test_critique_loop_revises_then_settles(self):
        class FirstHoldsThenAgrees:
            mode = "test"
            def __init__(self):
                self.drafts = []
            def critique(self, invoice, findings):
                from workbench.flow import policy_disposition
                self.drafts.append(policy_disposition(findings))
                if len(self.drafts) == 1:
                    return {"source":"test","status":"validated_output","recommendation":"hold","reason":"Vendor looks new."}
                return {"source":"test","status":"validated_output","recommendation":"no_change","reason":"Hold is right."}
        reviewer = FirstHoldsThenAgrees()
        r = InvoiceFlow(self.db, reviewer).run(self.invoice(synthetic()))
        vp = next(stage for stage in r["timeline"] if stage["stage"] == "vp_review")
        self.assertEqual(reviewer.drafts, ["eligible_for_mock_payment", "human_review"])
        self.assertEqual(len(vp["critique_rounds"]), 2)
        self.assertEqual(r["outcome"], "REVIEW")
        self.assertIn("Vendor looks new.", [f for f in r["findings"] if f["code"] == "reviewer_hold"][0]["detail"])
        self.assertEqual(self.inspect("payments"), 0)

    def test_high_value_flag_applies_to_any_currency(self):
        r = self.flow.run(self.invoice(synthetic(currency="EUR", total=12000,
                                                 line_items=[{"item":"WidgetA","quantity":1,"unit_price":12000}])))
        self.assertIn("high_value", [f["code"] for f in r["findings"]])

    def test_structured_logs_cover_each_agent(self):
        with self.assertLogs("workbench", level="INFO") as logs:
            self.flow.run(self.invoice(synthetic()))
        events = [json.loads(line.split(":", 2)[2]) for line in logs.output]
        agents = {e["agent"] for e in events}
        self.assertTrue({"IngestionAgent", "ValidationAgent", "VPApprovalAgent", "PaymentAgent"} <= agents)
        self.assertEqual(events[-1]["outcome"], "SIMULATED_PAID")

    def test_cli_rejects_missing_invoice_path(self):
        root = Path(__file__).resolve().parents[1]
        proc = subprocess.run([sys.executable, str(root / "main.py"), "--invoice_path", str(self.root / "nope.txt"),
                               "--db", str(self.db)], capture_output=True, text=True, cwd=root)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("Invoice not found", proc.stderr)

    def test_http_same_pipeline_and_scope_checks(self):
        with make_server(self.db) as server:
            t = threading.Thread(target=server.serve_forever)
            t.start()
            base = f"http://127.0.0.1:{server.server_port}"
            def send(origin):
                return Request(base+"/api/run?name=sample.json", data=json.dumps(synthetic()).encode(),
                               headers={"Content-Type":"application/octet-stream","Origin":origin})
            try:
                self.assertIn(b"Invoice Workbench",urlopen(base, timeout=3).read())
                self.assertIn(b"use strict",urlopen(base+"/app.js", timeout=3).read())
                with self.assertRaises(HTTPError) as e:
                    urlopen(send("https://elsewhere.example"), timeout=3)
                self.assertEqual(e.exception.code,403)
                self.assertEqual(json.load(urlopen(send(base), timeout=3))["outcome"],"SIMULATED_PAID")
                ledger=json.load(urlopen(base+"/api/history", timeout=3))
                self.assertEqual(ledger[0]["invoice"]["number"],"INV-77")
            finally:
                server.shutdown()
                t.join()

    @unittest.skipUnless(Path("data/invoices/invoice_1001.txt").exists(), "run scripts/fetch_fixtures.sh")
    def test_reviewer_walkthrough_using_official_documents(self):
        fixtures = Path("data/invoices")
        clean = fixtures / "invoice_1001.txt"
        first, replay = self.flow.run(clean), self.flow.run(clean)
        self.assertEqual(first["outcome"], "SIMULATED_PAID")
        self.assertTrue(first["receipt"])
        self.assertEqual(replay["outcome"], "DUPLICATE")
        self.assertEqual(replay["receipt"], first["receipt"])
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT amount_cents FROM payments").fetchall(), [(500000,)])

        rejected = self.flow.run(fixtures / "invoice_1007.csv")
        self.assertEqual(rejected["outcome"], "REJECTED")
        self.assertIsNone(rejected["receipt"])
        self.assertCountEqual([f["code"] for f in rejected["findings"]],
                              ["stock_exceeded", "stock_exceeded", "total_mismatch", "high_value"])
        self.assertEqual(self.inspect("payments"), 1)

        original = self.flow.run(fixtures / "invoice_1004.json")
        revised = self.flow.run(fixtures / "invoice_1004_revised.json")
        self.assertEqual(original["outcome"], "SIMULATED_PAID")
        self.assertEqual(revised["outcome"], "REVIEW")
        self.assertIn("revision", [f["code"] for f in revised["findings"]])
        self.assertIsNone(revised["receipt"])
        self.assertEqual(self.inspect("payments"), 2)
        self.assertEqual(self.inspect("audit"), 5)

    @unittest.skipUnless(Path("data/invoices/invoice_1001.txt").exists(), "run scripts/fetch_fixtures.sh")
    def test_all_20_official_documents(self):
        batch = {p.name:self.flow.run(p) for p in sorted(Path("data/invoices").glob("invoice_*"))}
        self.assertEqual(len(batch), 20)
        self.assertEqual({s:sum(r["outcome"] == s for r in batch.values()) for s in
                         ("SIMULATED_PAID","REJECTED","REVIEW","DUPLICATE")},
                         {"SIMULATED_PAID":7,"REJECTED":9,"REVIEW":2,"DUPLICATE":2})
        self.assertIn("corrected",str(batch["invoice_1012.pdf"]["invoice"]["evidence"]))
        self.assertEqual(self.inspect("payments"), 7)
        self.assertEqual(self.inspect("audit"), 20)

if __name__ == "__main__":
    unittest.main()
