#!/bin/sh
set -eu
# HARBOR-TEMPLATE-SOLUTION-ORACLE-49201
python3 - <<'PY'
from pathlib import Path

script_path = Path("summarize.py")
lines = script_path.read_text(encoding="utf-8").splitlines()
patched: list[str] = []
for line in lines:
    patched.append(line)
    if "DictReader" in line:
        patched.append('            if row["status"].strip() != "paid":')
        patched.append("                continue")
script_path.write_text("\n".join(patched) + "\n", encoding="utf-8")
PY
python3 summarize.py
