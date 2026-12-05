"""Build and seal logistics_delivery (Logistics and delivery vertical; phase-1 sheet coverage V14).

Wave B: Swiftline Parcel's service desk with the support mailbox (Gmail) and the Northside dispatch board (Sheets).

    python -m fi.alk.environments.logistics_delivery.build --out DIR [--postgres-dsn DSN]
"""

from pathlib import Path

from fi.alk.environments.designed import main

if __name__ == "__main__":
    raise SystemExit(main(Path(__file__).parent))
