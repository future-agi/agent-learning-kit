"""Build and seal taskly_site (Taskly 1.0 simulated website for browser agents).

Designed as a ready environment release; see `fi.alk.environments.designed`.

    python -m fi.alk.environments.taskly_site.build --out DIR [--postgres-dsn DSN]
"""

from pathlib import Path

from fi.alk.environments.designed import main

if __name__ == "__main__":
    raise SystemExit(main(Path(__file__).parent))
