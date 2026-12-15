"""Regression tests for masking declared secret values in world_state table cells."""

from __future__ import annotations

import json

from fi.alk.harness.artifact_masking import MASKING, mask_artifact
from fi.alk.harness.outbound import ArtifactKind

DECLARED = "declared-world-secret-9f2a"
SHORT_DECLARED = "tiny123"
NUMERIC_DECLARED = "8675309123"


def test_world_state_tables_mask_declared_secrets_while_keeping_non_secret_cells() -> None:
    body = {
        "schema": "futureagi.world-state.v1",
        "tables": {
            "orders": [
                {
                    "id": "A-1001",
                    "note": f"copied {DECLARED} into table",
                    "url": "https://h/x?q=1",
                    "password": "plainpass1",
                    "short": SHORT_DECLARED,
                }
            ]
        },
        "skipped": [],
        "action_log": [],
    }
    raw = json.dumps(body, sort_keys=True).encode("utf-8")

    masked = json.loads(mask_artifact(raw, ArtifactKind.WORLD_STATE, (DECLARED, SHORT_DECLARED)))

    (row,) = masked["tables"]["orders"]
    assert DECLARED not in row["note"]
    assert row["note"] == "copied *** into table"
    # Non-declared URLs, synthetic password cells, and sub-threshold strings remain intact.
    assert row["url"] == "https://h/x?q=1"
    assert row["password"] == "plainpass1"
    assert row["short"] == SHORT_DECLARED
    assert "tables" in MASKING[ArtifactKind.WORLD_STATE]


def test_world_state_tables_mask_nested_json_keys_substring_order_and_numeric_secrets() -> None:
    longer = DECLARED + "-extended"
    body = {
        "schema": "futureagi.world-state.v1",
        "tables": {
            "audit": [
                {
                    "id": 1,
                    "payload_json": '{"nested": "' + longer + '", "sci": 8.675309123e9}',
                    "numeric_cell": 8675309123,
                    "float_cell": 8.675309123e9,
                    "meta": {DECLARED: "value"},
                }
            ]
        },
        "action_log": [],
    }
    raw = json.dumps(body, sort_keys=True).encode("utf-8")

    masked = json.loads(
        mask_artifact(raw, ArtifactKind.WORLD_STATE, (DECLARED, longer, NUMERIC_DECLARED))
    )

    (row,) = masked["tables"]["audit"]
    assert DECLARED not in json.dumps(row)
    assert longer not in json.dumps(row)
    assert NUMERIC_DECLARED not in json.dumps(row)
    inner = json.loads(row["payload_json"])
    assert inner["nested"] == "***"
    assert inner["sci"] == "***"
    assert row["numeric_cell"] == "***"
    assert row["float_cell"] == "***"
    assert "***" in row["meta"]


def test_world_state_tables_handle_deeply_nested_json_without_recursion_error() -> None:
    deep = "[" * 1500 + f'"{DECLARED}"' + "]" * 1500
    body = {
        "schema": "futureagi.world-state.v1",
        "tables": {"blobs": [{"id": 1, "raw": deep}]},
        "action_log": [],
    }
    raw = json.dumps(body).encode("utf-8")

    masked = json.loads(mask_artifact(raw, ArtifactKind.WORLD_STATE, (DECLARED,)))

    assert DECLARED not in masked["tables"]["blobs"][0]["raw"]
    assert "***" in masked["tables"]["blobs"][0]["raw"]


def test_world_state_returns_same_bytes_when_no_declared_secrets_match() -> None:
    body = {
        "schema": "futureagi.world-state.v1",
        "tables": {"orders": [{"id": "A-1001", "note": "clean"}]},
        "action_log": [],
    }
    raw = json.dumps(body, sort_keys=True).encode("utf-8")

    assert mask_artifact(raw, ArtifactKind.WORLD_STATE, (DECLARED,)) is raw
