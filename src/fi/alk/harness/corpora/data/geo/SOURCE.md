# Bundled Natural Earth Geodata

`GEODATA_VERSION = "natural-earth-110m+50m/2024.1"`

## License & Public Domain Status

Both GeoJSON files in this directory originate from **Natural Earth** (`https://www.naturalearthdata.com/`), which is dedicated to the **public domain** (`https://www.naturalearthdata.com/about/terms-of-use/`). No attribution or copyright restriction is required for redistribution or commercial use.

## Files

| File | Features | Size (bytes) | SHA-256 | Properties Used |
|---|---:|---:|---|---|
| `ne_110m_admin_0_countries.geojson` | 177 | 838726 | `6866c877d39cba9c357620878839b336d569f8c662d3cfab4cb1dbe2d39c977f` | `ADMIN`, `NAME`, `CONTINENT`, `SUBREGION` |
| `ne_50m_populated_places.geojson` | 1251 | 850767 | `8e70756b39fae9bcdc1e332bfc510c024c5edd3a13203ffd20092ee37b61d978` | `name` |

## Versioning Policy

Any update to either file changes offline reverse-geocoding text and country/subregion partial credit; bump `GEODATA_VERSION` in `geo_places.py` whenever either file changes.
