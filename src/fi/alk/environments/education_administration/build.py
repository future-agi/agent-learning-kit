"""Build and seal education_administration (Education administration vertical; phase-1 sheet coverage V10).

Written from the phase-1 sheet task V10; see `fi.alk.environments.designed`.

    python -m fi.alk.environments.education_administration.build --out DIR [--postgres-dsn DSN]
"""

from pathlib import Path

from fi.alk.environments.designed import main

if __name__ == "__main__":
    raise SystemExit(main(Path(__file__).parent))
