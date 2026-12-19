"""Offline seal-time dataset, reference builders, unified sealer registry, and verification CLI.

Exports the complete registry of:
- **15 commercially clean hosted bundles** (:data:`HOSTED_BUNDLES`)
- **4 BYO-only bundles** (:data:`BYO_ONLY_BUNDLES`: ``nayana_ocr``, ``fineproof``,
  ``mimo_v26_rl``, ``latex_ocr``) that fail closed whenever ``--hosted`` sealing is requested.
"""

from __future__ import annotations

from ._catalog import (
    ALL_BUNDLES,
    BUNDLE_ENV_SCHEMA,
    BUNDLE_SPECS,
    BUNDLE_SUITE_SCHEMA,
    BYO_ONLY_BUNDLES,
    CATALOG_MANIFEST_SCHEMA,
    DEFAULT_GCS_BUCKET,
    DEFAULT_GCS_PREFIX,
    GCS_UPLOAD_MANIFEST_SCHEMA,
    HOSTED_BUNDLES,
    HOSTED_UPSTREAM_CEILING,
    SEALERS,
    SEALING_REPORT_SCHEMA,
    BundleSpec,
    BundleVerificationResult,
    SealedBundleRecord,
    build_catalog_entry,
    get_bundle_spec,
    seal_all_bundles,
    seal_bundle,
    verify_all_bundles,
    verify_sealed_bundle,
    write_catalog_manifest,
    write_gcs_upload_manifest,
)

__all__ = [
    "ALL_BUNDLES",
    "BUNDLE_ENV_SCHEMA",
    "BUNDLE_SPECS",
    "BUNDLE_SUITE_SCHEMA",
    "BYO_ONLY_BUNDLES",
    "CATALOG_MANIFEST_SCHEMA",
    "DEFAULT_GCS_BUCKET",
    "DEFAULT_GCS_PREFIX",
    "GCS_UPLOAD_MANIFEST_SCHEMA",
    "HOSTED_BUNDLES",
    "HOSTED_UPSTREAM_CEILING",
    "SEALERS",
    "SEALING_REPORT_SCHEMA",
    "BundleSpec",
    "BundleVerificationResult",
    "SealedBundleRecord",
    "build_catalog_entry",
    "get_bundle_spec",
    "seal_all_bundles",
    "seal_bundle",
    "verify_all_bundles",
    "verify_sealed_bundle",
    "write_catalog_manifest",
    "write_gcs_upload_manifest",
]
