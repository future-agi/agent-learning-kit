# DesignWorld Replica Notice

## Replica Code & Original Templates
The local web-replica editors (`site/` and `site/editors/`), world handlers (`handlers/`), pack/build utilities (`pack.py`, `build.py`), font manifest (`fonts.json`), and 12 original design templates (`fixtures/*.json`) in this package are original Future AGI code licensed under Apache-2.0.

The document schema (`alk.design-document.v1`), 12-operation editor semantics, and six-skin behaviour flag contract are aligned with FineEnvs / DesignGym's design-editor task interface so external packs can be authored locally without modifying runtime infrastructure.

## External Data & Fonts Policy
No third-party design template packs (such as VistaCreate or CanvasVAE / CDLA-Permissive-2.0 assets) and no binary font files (`.ttf`, `.otf`, `.woff`, `.woff2`) are bundled in this repository. The four declared OFL-1.1 font families (`Inter`, `Source Serif 4`, `JetBrains Mono`, `Noto Sans`) are fetched at sandbox image build time into `/opt/designworld-fonts/` alongside their `OFL.txt` licenses. Any additional external design pack must be supplied privately at author/build time by the operator under its own applicable license terms.
