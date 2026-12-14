"""Run a single invoice, a fixture folder, or the local reviewer console."""
import argparse
import json
import logging
import sys
from pathlib import Path

from workbench.flow import InvoiceFlow, VPReasoner


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--invoice_path", type=Path)
    action.add_argument("--batch", type=Path)
    action.add_argument("--serve", action="store_true")
    parser.add_argument("--db", type=Path, default=Path("state/workbench.sqlite"))
    parser.add_argument("--reviewer", choices=("offline", "ollama", "grok"), default="offline")
    parser.add_argument("--port", type=int, default=8040)
    parser.add_argument("--quiet", action="store_true", help="Suppress the per-agent JSON logs on stderr.")
    args = parser.parse_args()
    logging.basicConfig(stream=sys.stderr, format="%(message)s",
                        level=logging.WARNING if args.quiet else logging.INFO)
    if args.invoice_path and not args.invoice_path.is_file():
        hint = " Run scripts/fetch_fixtures.sh first." if "data/invoices" in args.invoice_path.as_posix() else ""
        parser.error(f"Invoice not found: {args.invoice_path}.{hint}")
    if args.serve:
        from workbench.web import serve
        return serve(args.db, args.port)
    flow = InvoiceFlow(args.db, VPReasoner(args.reviewer))
    if args.invoice_path:
        print(json.dumps(flow.run(args.invoice_path), indent=2, ensure_ascii=False))
    else:
        if not args.batch.is_dir():
            parser.error("Batch folder not found; run scripts/fetch_fixtures.sh if using the case fixtures.")
        files = sorted(p for p in args.batch.iterdir() if p.is_file() and not p.name.startswith("."))
        if not files:
            parser.error("Batch folder contains no files.")
        for p in files:
            print(json.dumps(flow.run(p), ensure_ascii=False))


if __name__ == "__main__":
    main()
