#!/usr/bin/env bash
# Starts an already-installed local Ollama and runs the synthetic demo. No pulls.
set -euo pipefail
cd "$(dirname "$0")/.."
python="${PYTHON:-.venv/bin/python}"
local_model="$PWD/state/local-model"
if [[ -x "$local_model/bin/ollama" ]]; then
  ollama="$local_model/bin/ollama"
  export OLLAMA_MODELS="$local_model/models"
else
  ollama="$(command -v ollama)"
fi
export OLLAMA_HOST=127.0.0.1:11434 OLLAMA_NO_CLOUD=1
export OLLAMA_MODEL="${OLLAMA_MODEL:-qwen2.5:1.5b-instruct}"
mkdir -p state
demo="$(mktemp -d "$PWD/state/model-review.XXXXXX")"
if curl --noproxy '*' -fsS --max-time 1 http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
  printf '%s\n' 'Port 11434 already has an Ollama server. Stop it before this isolated demo.' >&2
  exit 1
fi
"$ollama" serve > "$demo/server.log" 2>&1 &
pid=$!
trap 'kill "$pid" 2>/dev/null || true' EXIT
for _ in {1..30}; do
  if curl --noproxy '*' -fsS --max-time 1 http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then break; fi
  if ! kill -0 "$pid" 2>/dev/null; then break; fi
  sleep 1
done
curl --noproxy '*' -fsS --max-time 2 http://127.0.0.1:11434/api/tags >/dev/null
"$ollama" show "$OLLAMA_MODEL" >/dev/null || {
  printf 'Install %s in Ollama before running this offline demo.\n' "$OLLAMA_MODEL" >&2; exit 1;
}
"$python" main.py --reviewer ollama --db "$demo/demo.sqlite" --invoice_path data/invoices/invoice_1007.csv > "$demo/rejected.json"
"$python" main.py --reviewer ollama --db "$demo/demo.sqlite" --invoice_path data/invoices/invoice_1001.txt > "$demo/clean.json"
"$python" main.py --reviewer ollama --db "$demo/demo.sqlite" --invoice_path data/invoices/invoice_1001.txt > "$demo/replay.json"
"$python" - "$demo" <<'PY'
import json
import os
import sqlite3
import sys
from pathlib import Path

demo = Path(sys.argv[1])
expected = {"rejected": "REJECTED", "clean": "SIMULATED_PAID", "replay": "DUPLICATE"}
receipts = {}
for name, want in expected.items():
    row = json.loads((demo / f"{name}.json").read_text())
    vp = next((stage for stage in row["timeline"] if stage["stage"] == "vp_review"), {})
    critique = vp.get("critique", {})
    print(name, row["outcome"], json.dumps(critique), flush=True)
    assert critique.get("status") == "validated_output", "No validated local model response"
    assert critique.get("model") == os.environ["OLLAMA_MODEL"], "Wrong model reported"
    assert row["outcome"] == want, f"Expected {want}, got {row['outcome']}"
    receipts[name] = row["receipt"]
assert not receipts["rejected"] and receipts["clean"] == receipts["replay"] and receipts["clean"]
with sqlite3.connect(demo / "demo.sqlite") as db:
    assert db.execute("SELECT COUNT(*) FROM payments").fetchone() == (1,)
print("Verified one mock payment and three model-backed decisions; outputs:", demo)
PY
