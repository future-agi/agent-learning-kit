#!/bin/sh
set -eu
# HARBOR-TEMPLATE-VERIFIER-ORACLE-61804
python3 - <<'PY'
import json
import subprocess
import sys
from pathlib import Path

proc = subprocess.run([sys.executable, "summarize.py"], capture_output=True, text=True)
passed = False
verdict = "execution_failed"
if proc.returncode == 0 and Path("summary.json").is_file():
    payload = json.loads(Path("summary.json").read_text(encoding="utf-8"))
    if payload.get("paid_count") == 3 and payload.get("total_amount") == 400.0:
        passed = True
        verdict = "ok"
    else:
        verdict = "wrong_totals"

reward_dir = Path("/logs/verifier")
reward_dir.mkdir(parents=True, exist_ok=True)
(reward_dir / "reward-details.json").write_text(
    json.dumps({"parse_status": "ok", "verdict": verdict}) + "\n",
    encoding="utf-8",
)
(reward_dir / "reward.txt").write_text("1.0\n" if passed else "0.0\n", encoding="utf-8")
PY
