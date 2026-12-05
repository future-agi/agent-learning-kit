"""Build and seal utilities (Utilities vertical; phase-1 sheet coverage V04).

Written from the phase-1 sheet task V04; see `fi.alk.environments.designed`.

    python -m fi.alk.environments.utilities.build --out DIR [--postgres-dsn DSN]
"""

from pathlib import Path

from fi.alk.environments.designed import main

if __name__ == "__main__":
    raise SystemExit(main(Path(__file__).parent))
