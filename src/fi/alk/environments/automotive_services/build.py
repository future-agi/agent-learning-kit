"""Build and seal automotive_services (Automotive services vertical; phase-1 sheet coverage V08).

Written for Wave B; see `fi.alk.environments.designed`.

    python -m fi.alk.environments.automotive_services.build --out DIR
"""

from pathlib import Path

from fi.alk.environments.designed import main

if __name__ == "__main__":
    raise SystemExit(main(Path(__file__).parent))
