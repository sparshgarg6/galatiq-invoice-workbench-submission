# Acme Invoice Workbench

A local prototype for the Galatiq FDE case. It turns inconsistent invoices into a clear decision: **simulated paid**, **rejected**, **needs review**, or **duplicate**. Finance can see why an invoice landed there, what was corrected, and whether a simulated payment was recorded.

## Try it

Python 3.11+ and Git. The dependency install and fixture download need network access once; the invoice workflow runs locally without network access in offline mode.

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
./scripts/fetch_fixtures.sh

python main.py --invoice_path=data/invoices/invoice_1001.txt
python main.py --batch data/invoices --db state/batch.sqlite
python main.py --serve --db state/demo.sqlite
```

Open **http://127.0.0.1:8040**. Results go to stdout as JSON (batch output is JSON Lines); one structured JSON log line per agent step goes to stderr (`--quiet` hides them). The setup script retrieves Galatiq’s 20 sample invoices into `data/invoices/` from the pinned [case repository](https://github.com/galatiq-ai/galatiq-case-invoices) commit `2f15015`. The files aren’t redistributed here.

## How it works

```mermaid
flowchart LR
    A[IngestionAgent<br/>PDF · TXT · JSON · CSV · XML] --> B[ValidationAgent<br/>SQLite inventory tool + reconciliation]
    B --> C[VPApprovalAgent<br/>policy draft]
    C --> D{Critic}
    D -- hold --> C
    D -- agrees --> E[PaymentAgent<br/>mock ledger, idempotent]
    C -- reject / review --> F[Audit log with reasons]
    E --> F
```

| Brief asks for | Where it lives |
|---|---|
| Ingestion of messy formats, typos, missing data | `workbench/ingest.py`: format adapters, OCR-style digit repair with evidence, unreadable rows become warnings |
| Validation against SQLite inventory | `validate()` in `workbench/flow.py`; inventory is seeded with the brief's rows on first run |
| VP approval with a reflection or critique loop | `VPApprovalAgent` drafts from rules, then a critic re-derives the decision with its own inventory query and arithmetic. A hold revises the draft and the critic re-checks it (up to 2 rounds) |
| LLM integration | The critic can be xAI Grok (`--reviewer grok`) or a local Ollama model (`--reviewer ollama`), with a JSON-schema contract and fail-closed parsing. The default critic is rule-based so the prototype runs with no internet, as the brief requires |
| Payment or logged rejection | Mock ledger with a unique vendor/invoice key; every outcome, including rejections, is written to the audit table with reasons |
| Structured logs and results | JSON result on stdout, one JSON log line per agent step on stderr |

## Why it matters for Acme

| Pain point in the brief | What the prototype does about it |
|---|---|
| 30% error rate | Every line, subtotal and total is reconciled before payment; an invoice that doesn't add up cannot reach the ledger. |
| 5-day delays | Clean invoices can clear without a manual review (7 of the 20 samples); exceptions come with the reason attached. |
| Fraud and double payment | Zero-stock or unknown items, urgent wire requests and revisions are held; equivalent PDF/TXT copies reuse the first receipt (2 duplicates stopped in the sample set). |

### Three-minute reviewer walkthrough

Start the web app with a fresh database path. Run these examples in order in the same database so you can inspect the decision history.

| Submit | What to check |
|---|---|
| `invoice_1001.txt`, then submit it again | $5,000 simulated payment. The second submission is a duplicate and returns the same receipt; it doesn't record another payment. |
| `invoice_1007.csv` | Rejected. WidgetA and WidgetB both exceed available stock, and the total doesn't reconcile. The high-value flag is visible, but cannot override the findings. No receipt is issued. |
| `invoice_1004.json`, then `invoice_1004_revised.json` | The original receives a mock receipt. The revision goes to human review without issuing another receipt; compare it against the original mock receipt. Any purchase-order check is manual and outside this prototype. |

## Decisions and safeguards

| Stage | Tool or policy | Result |
|---|---|---|
| Document intake | Text-layer PDF, TXT, JSON, two CSV layouts, XML | Canonical invoice, cents, ISO dates, line items and correction evidence. Unreadable files enter review rather than guessing. |
| Inventory and reconciliation | SQLite inventory tool, grouped quantities and arithmetic | Unknown SKUs, zero stock, oversubscription, missing fields and money mismatches become explicit findings. |
| VP review | Rule-based draft, independent critic, bounded critique loop | Over 10,000 (any currency), a changed invoice, foreign currency or credible risk goes to review. The critic (rules by default, or a model) may add a hold; it can never override rules or authorize payment. |
| Mock payment and audit | Local SQLite ledger and audit log | A single transaction writes receipt and audit, with a unique vendor/invoice key. Equivalent PDF/TXT copies reuse the receipt. Revisions never create another receipt automatically. |

### Reasoning mode

The default critic is **rule-based and offline**: it re-queries inventory, recomputes totals and checks the threshold and revision flags on its own, then either agrees with the draft or asks for a hold, and lists what it checked. The optional CLI reviewer runs the same bounded critique contract against a local Ollama model or xAI Grok. It receives the draft disposition, validation flags, and a few non-identifying fields, not the raw invoice, vendor name, invoice amount or purchase details. Failure or malformed output sends the invoice to review. The UI is offline only.

```sh
# After running Ollama and installing the chosen model on this machine:
OLLAMA_MODEL=qwen2.5:1.5b-instruct python main.py --reviewer ollama --invoice_path=data/invoices/invoice_1001.txt
# Optional networked demo only, after setting XAI_API_KEY in your environment:
python main.py --reviewer grok --invoice_path=data/invoices/invoice_1001.txt
```

A real run with local **Ollama + Qwen2.5 1.5B Instruct** on the supplied synthetic examples verified structured critiques for rejection, a clean invoice and its replay. Only one mock payment was recorded. The model explanation is advice, not verified evidence; use the reconciled facts and final decision, not the free-text rationale, for payment. The optional Grok adapter is contract-tested with a stub; no live xAI call was made.

With the local model installed and port 11434 free, run `./scripts/demo_local_model.sh`. It starts a loopback-only Ollama process, runs the three cases with a fresh SQLite ledger, verifies the results and stops its process. It does not download a model or make cloud API calls. All payments are mock ledger entries; there is no bank integration.

## Verification

```sh
python -m unittest discover -s tests -v
```

A full run reports **22 passed, no skips**; the two fixture tests run against the downloaded sample invoices.

Against 20 supplied documents from a fresh database: **7** simulated payments, **9** rejections, **2** manual reviews and **2** duplicates. Tests cover the actual fixture sweep, money math, aggregate stock, the critic and its revise loop, per-agent logs, cutoff boundary, unsupported currency, revision holds, concurrent replays, API boundaries, and model failure. These are sample-corpus outcomes, not production accuracy, ROI, or savings claims.

## Scope and next steps

This is intake and triage, not a bank, ERP or production approval system. Inventory is a static availability reference; it does not decrement with invoice payment. The prototype compares against inventory, not a purchase order or a goods-received record. Payment records use normalized vendor names plus invoice number; production should use authoritative vendor and PO IDs. There is no OCR for image-only PDFs, live email ingestion, permissioned reviewer queue, exception override, or banking integration. Next I’d add confidence/provenance for line-item evidence, PO and goods-receipt matching, and authenticated human signoff before integrating any payment rail. Pilot metrics: time to a reviewable packet, manual touch rate, false clears and duplicate payments prevented.
