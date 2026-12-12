"""Build and seal hospitality (Hospitality vertical; phase-1 sheet coverage V07).

Written for Wave B; see `fi.alk.environments.designed`.

    python -m fi.alk.environments.hospitality.build --out DIR
"""

from pathlib import Path

from fi.alk.environments.designed import main

if __name__ == "__main__":
    raise SystemExit(main(Path(__file__).parent))
