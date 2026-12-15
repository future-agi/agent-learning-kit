"""Build and seal insurance (Insurance vertical; phase-1 sheet coverage V05).

Written from the phase-1 sheet task V05; see `fi.alk.environments.designed`.

    python -m fi.alk.environments.insurance.build --out DIR [--postgres-dsn DSN]
"""

from pathlib import Path

from fi.alk.environments.designed import main

if __name__ == "__main__":
    raise SystemExit(main(Path(__file__).parent))
