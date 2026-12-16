# DesignWorld Replica Notice

## Replica Code & Synthetic Fixtures
The local web-replica editor (`site/`), world handlers (`handlers/`), pack/build utilities (`pack.py`, `build.py`), and synthetic test fixtures (`fixtures/*.json`) in this package are original Future AGI code licensed under Apache-2.0.

The document schema (`alk.design-document.v1`) and 12-operation editor semantics are aligned with FineEnvs / DesignGym's design-editor task interface so external packs can be authored locally without modifying runtime infrastructure.

## External Data & Fonts Policy
No third-party design template packs (such as VistaCreate templates) and no third-party font files are bundled in this repository or in the default sandbox image. Any external design pack or font set must be supplied privately at author/build time by the operator under its own applicable license terms.
