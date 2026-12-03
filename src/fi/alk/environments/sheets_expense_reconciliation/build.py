"""Build and seal sheets_expense_reconciliation (M10, Google Sheets: expense reconciliation with approved row updates).

    python -m fi.alk.environments.sheets_expense_reconciliation.build --out DIR [--postgres-dsn DSN]
"""

from pathlib import Path

from fi.alk.environments.designed import main

if __name__ == "__main__":
    raise SystemExit(main(Path(__file__).parent))
