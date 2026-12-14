"""Unit tests for public benchmark user-agent runtime fixes.

Covers:
1. Self-contained benchmark subset sealing with Platform's zero-ALK synthetic catalog IDs
   (gsm8k-1/2, bfcl-simple-1/2, humaneval-1/2) while still failing closed on bogus IDs.
2. `benchmark_mcp_proxy` health check, loopback-only target file enforcement, `/mcp`
   forwarding, and optional tool_routed name remapping.
3. `build_hosted_benchmark_agent_driver` merging `leased_runtime` endpoints (`target_http`)
   and metadata (`world_door_route`, `world_door_mark`, `benchmark_observation`).
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from fi.alk.bench.hosted_benchmark_entrypoint import (
    BENCHMARK_JOB_SCHEMA,
    main as entrypoint_main,
)
from fi.alk.harness.benchmark_mcp_proxy import _read_target_url, make_handler
from fi.alk.harness.benchmark_world_dispatch import (
    build_hosted_benchmark_agent_driver,
)
from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeEndpoint
from fi.alk.harness.runtime import RuntimeState


@pytest.mark.parametrize(
    ("benchmark_id", "synthetic_ids", "expected_prefix"),
    [
        ("gsm8k", ["gsm8k-1", "gsm8k-2"], "gsm8k-"),
        ("bfcl-v3-simple", ["bfcl-simple-1", "bfcl-simple-2"], "bfcl-simple-"),
        ("humaneval-plus", ["humaneval-1", "humaneval-2"], "HumanEval/"),
    ],
)
def test_self_contained_subset_seal_resolves_catalog_placeholders(
    tmp_path: Path,
    benchmark_id: str,
    synthetic_ids: list[str],
    expected_prefix: str,
) -> None:
    parity_out = tmp_path / f"{benchmark_id}_parity"
    parity_job = tmp_path / f"{benchmark_id}_parity.json"
    parity_job.write_text(
        json.dumps(
            {
                "schema_version": BENCHMARK_JOB_SCHEMA,
                "action": "parity",
                "benchmark_id": benchmark_id,
                "task_selection_mode": "subset",
                "selected_task_ids": synthetic_ids,
                "subset_size": 2,
                "repeats": 1,
            }
        ),
        encoding="utf-8",
    )
    assert entrypoint_main(["--job", str(parity_job), "--output", str(parity_out)]) == 0
    parity_res = json.loads((parity_out / "result.json").read_text(encoding="utf-8"))
    assert parity_res["status"] == "completed"

    seal_out = tmp_path / f"{benchmark_id}_seal"
    seal_job = tmp_path / f"{benchmark_id}_seal.json"
    seal_job.write_text(
        json.dumps(
            {
                "schema_version": BENCHMARK_JOB_SCHEMA,
                "action": "seal",
                "benchmark_id": benchmark_id,
                "task_selection_mode": "subset",
                "selected_task_ids": synthetic_ids,
                "subset_size": 2,
                "is_subset": True,
                "subset_label": "Subset · 2 tasks",
                "repeats": 1,
                "expected_source_digest": parity_res["source_digest"],
                "parity_summary": {
                    "is_matched": True,
                    "matched": parity_res["parity_report"]["matched"],
                    "total": parity_res["parity_report"]["total"],
                    "known_failures": parity_res["parity_report"]["known_failures"],
                    "known_failure_task": parity_res["parity_report"]["known_failure_task"],
                    "known_failure_matched": True,
                    "verification_mode": parity_res["verification_mode"],
                    "fixture_digest": parity_res["parity_report"]["fixture_digest"],
                    "source_digest": parity_res["source_digest"],
                },
            }
        ),
        encoding="utf-8",
    )
    assert entrypoint_main(["--job", str(seal_job), "--output", str(seal_out)]) == 0
    seal_res = json.loads((seal_out / "result.json").read_text(encoding="utf-8"))
    assert seal_res["status"] == "completed"
    selected = seal_res["selected_task_ids"]
    assert len(selected) == 2
    assert all(tid.startswith(expected_prefix) for tid in selected)


def test_self_contained_subset_seal_still_rejects_bogus_explicit_task_ids(
    tmp_path: Path,
) -> None:
    parity_out = tmp_path / "bogus_parity"
    parity_job = tmp_path / "bogus_parity.json"
    parity_job.write_text(
        json.dumps(
            {
                "schema_version": BENCHMARK_JOB_SCHEMA,
                "action": "parity",
                "benchmark_id": "gsm8k",
                "task_selection_mode": "subset",
                "selected_task_ids": ["gsm8k-1"],
                "subset_size": 1,
                "repeats": 1,
            }
        ),
        encoding="utf-8",
    )
    assert entrypoint_main(["--job", str(parity_job), "--output", str(parity_out)]) == 0
    parity_res = json.loads((parity_out / "result.json").read_text(encoding="utf-8"))

    seal_out = tmp_path / "bogus_seal"
    seal_job = tmp_path / "bogus_seal.json"
    seal_job.write_text(
        json.dumps(
            {
                "schema_version": BENCHMARK_JOB_SCHEMA,
                "action": "seal",
                "benchmark_id": "gsm8k",
                "task_selection_mode": "subset",
                "selected_task_ids": ["totally-bogus-task-id"],
                "repeats": 1,
                "expected_source_digest": parity_res["source_digest"],
                "parity_summary": {
                    "is_matched": True,
                    "matched": parity_res["parity_report"]["matched"],
                    "total": parity_res["parity_report"]["total"],
                    "known_failures": parity_res["parity_report"]["known_failures"],
                    "known_failure_task": parity_res["parity_report"]["known_failure_task"],
                    "known_failure_matched": True,
                    "verification_mode": parity_res["verification_mode"],
                    "fixture_digest": parity_res["parity_report"]["fixture_digest"],
                    "source_digest": parity_res["source_digest"],
                },
            }
        ),
        encoding="utf-8",
    )
    assert entrypoint_main(["--job", str(seal_job), "--output", str(seal_out)]) != 0
    res = json.loads((seal_out / "result.json").read_text(encoding="utf-8"))
    assert res["status"] == "failed"
    assert res["failure"]["code"] == "unresolved_benchmark_tasks"


def test_benchmark_mcp_proxy_forwards_mcp_and_enforces_loopback(tmp_path: Path) -> None:
    received: list[dict[str, Any]] = []

    class _Upstream(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            received.append(body)
            resp = json.dumps({"jsonrpc": "2.0", "id": body.get("id"), "result": {"ok": True}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

    upstream = HTTPServer(("127.0.0.1", 0), _Upstream)
    up_port = upstream.server_address[1]
    up_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    up_thread.start()

    target_file = tmp_path / "benchmark_world_url.txt"
    # Non-loopback URL must be rejected
    target_file.write_text("http://example.com:8080\n", encoding="utf-8")
    assert _read_target_url(target_file) is None

    proxy = HTTPServer(
        ("127.0.0.1", 0),
        make_handler(target_file, {"lookup_order": "get_order_details"}),
    )
    proxy_port = proxy.server_address[1]
    proxy_thread = threading.Thread(target=proxy.serve_forever, daemon=True)
    proxy_thread.start()
    try:
        # Healthz responds 200 even with no active target
        with urllib.request.urlopen(f"http://127.0.0.1:{proxy_port}/healthz", timeout=5) as r:
            assert r.status == 200

        # Active loopback target forwards & remaps tool name
        target_file.write_text(f"http://127.0.0.1:{up_port}\n", encoding="utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{proxy_port}/mcp",
            data=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": "lookup_order", "arguments": {"order_id": "W1"}},
                }
            ).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.status == 200
            out = json.loads(r.read().decode("utf-8"))
            assert out["result"]["ok"] is True
        assert received[-1]["params"]["name"] == "get_order_details"
    finally:
        proxy.shutdown()
        proxy.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_build_hosted_benchmark_agent_driver_merges_leased_runtime() -> None:
    captured: dict[str, Any] = {}

    class _FakeRunner:
        def run(self, scenario: Any, runtime: EnvironmentRuntime) -> dict[str, Any]:
            captured["scenario"] = scenario
            captured["runtime"] = runtime
            return {"outputs": ["42"]}

    leased = EnvironmentRuntime(
        runtime_id="rt-leased",
        world_index=1,
        bundle_digest="sha256:" + ("a" * 64),
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(
                capability="target_http",
                protocol="http",
                address="http://127.0.0.1:18080",
            )
        },
        metadata={
            "world_door_route": "mcp",
            "world_door_mark": "/tmp/world-door.installed",
        },
    )
    driver = build_hosted_benchmark_agent_driver(_FakeRunner())
    res = driver(
        object(),  # type: ignore[arg-type]
        {"task_id": "gsm8k-01", "prompt": "What is 6*7?", "world_runtime": "verifiable_reasoning_world"},
        tool_server_url="http://127.0.0.1:19090",
        leased_runtime=leased,
    )
    assert res == {"outputs": ["42"]}
    rt = captured["runtime"]
    assert rt.endpoints["target_http"].address == "http://127.0.0.1:18080"
    assert rt.endpoints["world_mcp"].address == "http://127.0.0.1:19090/mcp"
    assert rt.metadata["world_door_route"] == "mcp"
    assert rt.metadata["world_door_mark"] == "/tmp/world-door.installed"
    assert rt.metadata["benchmark_observation"]["prompt"] == "What is 6*7?"


def test_scenario_source_load_one_reads_public_benchmark_task_id(tmp_path: Path) -> None:
    from fi.alk.harness.scenario_source import load_one

    folder = tmp_path / "gsm8k_0"
    folder.mkdir()
    (folder / "scenario.json").write_text(
        json.dumps({"task_id": "gsm8k-0", "prompt": "What is 2+2?"}),
        encoding="utf-8",
    )
    compiled = load_one(folder, defer_execution=True)
    assert compiled.scenario_key == "gsm8k-0"


def test_process_preflight_allows_no_sql_store_for_public_benchmark() -> None:
    from fi.alk.harness.bundle_v2 import (
        BUNDLE_V2_SCHEMA_VERSION,
        BundleProvenanceV2,
        BundleRuntimeV2,
        EnvironmentBundleV2,
        EvidenceSeam,
        ProcessUser,
        RuntimeKindV2,
        SourceProcess,
        StartedCheck,
    )
    from fi.alk.harness.process_preflight import PreflightError, _verify_no_sql_store

    def _bundle(meta: dict[str, Any]) -> EnvironmentBundleV2:
        return EnvironmentBundleV2(
            schema_version=BUNDLE_V2_SCHEMA_VERSION,
            digest="sha256:" + ("0" * 64),
            name="bench_bundle",
            runtime=BundleRuntimeV2(
                kind=RuntimeKindV2.PROCESS,
                evidence_seam=EvidenceSeam.TOOL_TRACE,
                control_service="agent",
            ),
            processes=[
                SourceProcess(
                    name="agent",
                    working_directory=".",
                    run_command=["python3", "server.py"],
                    environment={"PORT": "{{PORT_agent}}"},
                    started_check=StartedCheck(port=True, timeout_seconds=30),
                    user=ProcessUser.SVC_AGENT,
                    depends_on=[],
                )
            ],
            seed=None,
            capabilities={},
            readiness=[],
            files=[],
            provenance=BundleProvenanceV2(
                source_kind="release",
                source_digest="0" * 64,
                generator="test",
                generator_version="1",
                adopted_files=[],
                generated_files=[],
            ),
            metadata=meta,
        )

    # Public benchmark process bundle without Postgres is allowed
    _verify_no_sql_store(_bundle({"public_benchmark": True}))
    # Non-benchmark process bundle without Postgres still fails closed
    with pytest.raises(PreflightError, match="no_sql_store"):
        _verify_no_sql_store(_bundle({}))


def test_build_hosted_benchmark_agent_driver_matches_execution_manifest_keys() -> None:
    from types import SimpleNamespace

    captured: dict[str, Any] = {}

    class _FakeRunner:
        def run(self, scenario: Any, runtime: EnvironmentRuntime) -> dict[str, Any]:
            captured["scenario"] = scenario
            return {"outputs": ["ok"]}

    sc_trial_1 = SimpleNamespace(
        scenario_key="hex_exec_key_trial_1",
        source_scenario_key="gsm8k-0",
        scenario_id="sc-1",
    )
    sc_trial_2 = SimpleNamespace(
        scenario_key="hex_exec_key_trial_2",
        source_scenario_key="gsm8k-0",
        scenario_id="sc-1",
    )
    driver = build_hosted_benchmark_agent_driver(
        _FakeRunner(),
        scenarios=[sc_trial_1, sc_trial_2],
    )
    driver(
        object(),  # type: ignore[arg-type]
        {"task_id": "gsm8k-0", "execution_scenario_key": "hex_exec_key_trial_2"},
    )
    assert captured["scenario"].scenario_key == "hex_exec_key_trial_2"
    assert captured["scenario"].source_scenario_key == "gsm8k-0"


def test_in_process_door_bootstrap_flattens_var_keyword_arguments() -> None:
    from fi.alk.harness.in_process_door_bootstrap import _arguments

    def _var_kw_tool(**kwargs: Any) -> str:
        return str(kwargs)

    def _mixed_tool(order_id: str, **extra: Any) -> str:
        return order_id + str(extra)

    assert _arguments(_var_kw_tool, (), {"order_id": "W2378156"}) == {
        "order_id": "W2378156"
    }
    assert _arguments(_mixed_tool, ("W2378156",), {"reason": "damaged"}) == {
        "order_id": "W2378156",
        "reason": "damaged",
    }
