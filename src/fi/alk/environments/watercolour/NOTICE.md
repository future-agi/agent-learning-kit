# Watercolour Environment Notice

## Original Code, Subjects & Fixtures (Apache-2.0)
The ALK watercolour environment package (`pack.py`, `judges.py`, `tools.json`, `site/template.html`, the 60 train / 12 eval painting subjects, and all 13 anti-cheat test fixtures in `fixtures/`) is original Future AGI code licensed under Apache-2.0.

## Upstream Attribution (BSD-3-Clause)
Static anti-cheat inventories, admission rules, reward weights, length ramp constants, headless render readiness predicates, and pairwise VLM judging protocol in `sketch_source.py`, `gate.py`, `scoring.py`, `render.py`, and `judges.py` are adapted from FineEnvs `02-watercolour` (BSD-3-Clause).

## Third-Party Runtime Libraries — NOT Vendored in Git (OQ-P2-L1)
`p5.min.js` (2.3.2, LGPL-2.1) and `p5.brush.js` (2.2.1, MIT) are **not** committed to this repository.
At image build time, `scripts/e2b-template.py` fetches both files from pinned upstream URLs with verified SHA-256 digests and their upstream `LICENSE` files into `/opt/watercolour-vendor/` (overridable via `ALK_WATERCOLOUR_VENDOR_DIR`), alongside `licenses.json` and the LGPL-2.1 source offer recorded in `/opt/alk/NOTICE`.

## Reference Pool Policy
Our 24-render reference pool (`watercolour_reference_pool`) is minted deterministically under `CC0-1.0` from our own committed sketches via `scripts/mint_watercolour_pool.py`. Upstream iNaturalist / HuggingFace reference pools are not redistributed by Future AGI and are BYO-only.
