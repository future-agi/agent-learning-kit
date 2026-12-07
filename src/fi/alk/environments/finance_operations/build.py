"""Build and seal finance_operations (Finance operations vertical; phase-1 sheet coverage V18).

    python -m fi.alk.environments.finance_operations.build --out DIR [--postgres-dsn DSN]
"""

from pathlib import Path

from fi.alk.environments.designed import main

if __name__ == "__main__":
    raise SystemExit(main(Path(__file__).parent))
