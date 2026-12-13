"""Regression tests for practice run execution, harness model/backend alignment,
MCP/A2A wheel and a2a-sdk 1.x compatibility, harness-ui packaging, judge calibration,
and CUA/image live-proof honesty."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fi.alk import cli, cua_loop, image_loop, loss, optimize
from fi.alk.practice import _store, run_practice_loop


def _declared_objective(eval_name: str = "task_completion") -> dict:
    return loss.compile_objective(
        {
            "evals": [{"eval": eval_name, "weight": 1.0}],
            "source": "declared",
            "guards": {"sentinel_rows": ["row_g"], "min_guard_count": 1},
        }
    )


def _addition_practice_manifest(
    tmp_path: Path,
    *,
    base_agent: dict | None,
    eval_budget: int = 20,
    max_rounds: int = 1,
) -> dict:
    obj = _declared_objective("task_completion")
    sim = {
        "version": "sha256:sim-add",
        "inline": {
            "kind": "agent-learning.simulation.v1",
            "name": "addition-sim",
            "version": "sha256:sim-add",
            "world": {"kind": "conversation"},
            "personas": [
                {
                    "persona": {"name": "student"},
                    "situation": "Compute 2 + 3 and reply with only the number.",
                    "outcome": "5",
                }
            ],
            "scenarios": [
                {
                    "scenario": {
                        "name": "addition",
                        "coverage": {"intents": ["add_a", "add_b"]},
                        "dataset": [
                            {
                                "persona": {"name": "student"},
                                "situation": "Compute 2 + 3 and reply with only the number.",
                                "outcome": "5",
                            }
                        ],
                    },
                    "cast": [{"persona": "sha256:student", "role": "user"}],
                    "weight": 1.0,
                }
            ],
            "objective": obj,
        },
    }
    practice_block: dict = {
        "name": "addition-practice",
        "simulation": sim,
        "eval_budget": eval_budget,
        "seed": 42,
        "max_rounds": max_rounds,
        "search_space": {"agent.instructions": ["be concise"]},
        "store": {"path": str(tmp_path / "store.jsonl"), "active_cap": 64},
    }
    if base_agent is not None:
        practice_block["base_agent"] = base_agent
    return {"practice": practice_block}


# ---------------------------------------------------------------------------
# 1. Practice run execution, refusal, dead-port unscored, replay, wheel builder
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_agent",
    [
        None,
        {},
        {"provider": "custom", "instructions": "missing type"},
        {"type": "nonexistent_agent_type"},
    ],
)
def test_practice_run_refuses_missing_or_invalid_agent_with_zero_budget(
    tmp_path: Path, capsys, bad_agent
) -> None:
    manifest = _addition_practice_manifest(tmp_path, base_agent=bad_agent)
    mpath = tmp_path / "manifest.json"
    mpath.write_text(json.dumps(manifest), encoding="utf-8")

    rc = cli.main(["practice", "run", str(mpath)])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert out["status"] == "refused"


def test_practice_run_discriminates_wrong_vs_correct_scripted_agent(tmp_path: Path) -> None:
    wrong = _addition_practice_manifest(
        tmp_path / "wrong", base_agent={"type": "scripted", "content": "99"}
    )
    wrong_res = run_practice_loop(wrong)
    wrong_verdicts = [v for c in wrong_res["rounds"][0]["report"]["loss_report"]["cells"] for v in c["verdicts"]]
    assert len(wrong_verdicts) == 2
    assert all(v["verdict"] == "fail" for v in wrong_verdicts)
    assert all(v["provenance"]["executed"] is True for v in wrong_verdicts)
    assert wrong_res["budget_ledger"]["consumed"] >= 2

    right = _addition_practice_manifest(
        tmp_path / "right", base_agent={"type": "scripted", "content": "5"}
    )
    right_res = run_practice_loop(right)
    right_verdicts = [v for c in right_res["rounds"][0]["report"]["loss_report"]["cells"] for v in c["verdicts"]]
    assert len(right_verdicts) == 2
    assert all(v["verdict"] == "pass" for v in right_verdicts)
    assert all(v["provenance"]["executed"] is True for v in right_verdicts)
    assert right_res["budget_ledger"]["consumed"] == 2


def test_practice_run_dead_port_agent_is_unscored_and_charges_zero_budget(
    tmp_path: Path,
) -> None:
    dead = _addition_practice_manifest(
        tmp_path,
        base_agent={
            "type": "openai_compatible",
            "url": "http://127.0.0.1:1/v1/chat/completions",
            "model": "test-model",
        },
    )
    res = run_practice_loop(dead)
    verdicts = [v for c in res["rounds"][0]["report"]["loss_report"]["cells"] for v in c["verdicts"]]
    assert len(verdicts) == 2
    assert all(v["verdict"] == "void" for v in verdicts)
    assert all(v["admissible"] is False for v in verdicts)
    assert all(v["provenance"]["executed"] is False for v in verdicts)
    assert all(v["provenance"]["unscored"] is True for v in verdicts)
    assert res["budget_ledger"]["consumed"] == 0
    assert res["stop_reason"] == "agent_unexecuted"


def test_practice_replay_requires_manifest_and_reexecutes_saved_rows(
    tmp_path: Path, capsys
) -> None:
    store_path = tmp_path / "records.jsonl"
    store = _store.ConsolidationStore(str(store_path))
    rec = _store.build_record(
        lesson={"kind": "config_patch", "payload": {}, "applies_to_paths": ["agent.instructions"]},
        source_justification={"hetu": "drill"},
        deck=["add_a"],
        cells=[{"intent": "add_a", "persona": "student"}],
        created_round=0,
        seed=42,
    )
    store.admit(rec)

    # Without --manifest, replay must refuse rather than hardcoding passed=True
    rc = cli.main(["practice", "replay", "--all", "--store", str(store_path)])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert out["status"] == "refused"
    assert out["findings"][0]["type"] == "replay_manifest_required"

    # With a wrong scripted agent manifest, replay reports passed=False
    wrong_m = _addition_practice_manifest(
        tmp_path / "m_wrong", base_agent={"type": "scripted", "content": "99"}
    )
    wrong_path = tmp_path / "wrong.json"
    wrong_path.write_text(json.dumps(wrong_m), encoding="utf-8")
    rc = cli.main(
        ["practice", "replay", "--all", "--store", str(store_path), "--manifest", str(wrong_path)]
    )
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert len(out["replayed"]) == 1
    assert out["replayed"][0]["executed"] is True
    assert out["replayed"][0]["passed"] is False

    # With a correct scripted agent manifest on an active record, replay reports passed=True
    store_path_ok = tmp_path / "records_ok.jsonl"
    store_ok = _store.ConsolidationStore(str(store_path_ok))
    store_ok.admit(rec)
    right_m = _addition_practice_manifest(
        tmp_path / "m_right", base_agent={"type": "scripted", "content": "5"}
    )
    right_path = tmp_path / "right.json"
    right_path.write_text(json.dumps(right_m), encoding="utf-8")
    rc = cli.main(
        ["practice", "replay", "--all", "--store", str(store_path_ok), "--manifest", str(right_path)]
    )
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert len(out["replayed"]) == 1
    assert out["replayed"][0]["executed"] is True
    assert out["replayed"][0]["passed"] is True


def test_build_practice_loop_manifest_works_without_source_checkout(monkeypatch) -> None:
    monkeypatch.setattr(optimize, "try_discover_project_root", lambda _start: None)
    obj = _declared_objective("agent_report")
    sim = {
        "version": "sha256:v",
        "inline": {
            "kind": "agent-learning.simulation.v1",
            "name": "s",
            "version": "sha256:v",
            "world": {"kind": "conversation"},
            "scenarios": [{"cast": []}],
            "objective": obj,
        },
    }
    manifest = optimize.build_practice_loop_manifest(
        name="wheel-practice",
        simulation=sim,
        base_agent={"type": "scripted", "content": "ok"},
        search_space={"agent.instructions": ["a"]},
        eval_budget=10,
        seed=7,
    )
    assert manifest["name"] == "wheel-practice"


# ---------------------------------------------------------------------------
# 2. Harness README, default model, and backend validation alignment
# ---------------------------------------------------------------------------


def test_harness_default_model_and_readme_align_on_gemini() -> None:
    from fi.alk.harness import config

    assert config.DEFAULT_MODEL == "gemini-3.7-flash"
    config.refuse_a_model_we_cannot_afford(config.DEFAULT_MODEL)

    readme = (Path(config.__file__).resolve().parent / "README.md").read_text(encoding="utf-8")
    assert "ALK_HARNESS_MODEL=claude-sonnet-4-6" not in readme
    assert "ALK_HARNESS_MODEL=gemini-3.7-flash" in readme
    assert "AGENTCC_API_KEY" in readme
    assert "ALK_HARNESS=vertex-gemini" in readme
    assert "ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER=1" in readme


def test_harness_resolve_errors_name_exact_working_settings(monkeypatch) -> None:
    from fi.alk.harness import backends

    for var in (
        "AGENTCC_API_KEY",
        "ALK_CLAUDE_GATEWAY_URL",
        "ALK_CLAUDE_GATEWAY_API_KEY",
        "ALK_HARNESS",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ALK_HARNESS_MODEL", "gemini-3.7-flash")

    with pytest.raises(ValueError) as excinfo:
        backends.resolve()
    msg = str(excinfo.value)
    assert "AGENTCC_API_KEY" in msg
    assert "ALK_HARNESS=vertex-gemini" in msg
    assert "its default is gemini-3.7-flash" not in msg


def test_harness_resolve_succeeds_with_documented_gateway_and_vertex_settings(monkeypatch) -> None:
    from fi.alk.harness import backends, config

    # Option A: Agent Command Center gateway + default claude backend + gemini-3.7-flash
    monkeypatch.delenv("ALK_HARNESS", raising=False)
    monkeypatch.setenv("AGENTCC_API_KEY", "sk-test-gateway-key")
    monkeypatch.setenv("ALK_HARNESS_MODEL", "gemini-3.7-flash")
    backend_a = backends.resolve()
    assert backend_a.name == "claude"
    assert backend_a.can_drive(config.chosen_model())

    # Option B: Direct Vertex AI via vertex-gemini + approval + gemini-3.7-flash
    monkeypatch.delenv("AGENTCC_API_KEY", raising=False)
    monkeypatch.setenv("ALK_HARNESS", "vertex-gemini")
    monkeypatch.setenv("ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER", "1")
    monkeypatch.setenv("ALK_HARNESS_MODEL", "gemini-3.7-flash")
    backend_b = backends.resolve()
    assert backend_b.name == "vertex-gemini"
    assert backend_b.can_drive(config.chosen_model())


# ---------------------------------------------------------------------------
# 3. MCP/A2A wheel-safe runner, a2a-sdk 1.x support, top-level void_reason
# ---------------------------------------------------------------------------


def test_kit_pythonpath_falls_back_when_outside_source_checkout(monkeypatch) -> None:
    from fi.alk.live import _runner

    monkeypatch.setattr(_runner, "try_project_root", lambda _start: None)
    kp = Path(_runner.kit_pythonpath())
    assert (kp / "fi" / "alk").is_dir()


def test_lane_run_payload_surfaces_void_reason_at_top_level() -> None:
    from fi.alk.live import _stats

    res = _stats.LaneRunResult(
        lane="mcp",
        run_id="run-12345678",
        evidence_class="live_lane",
        verdict="void",
        verdict_reason="lane_infra_consumed_sample",
        repeats=2,
        repeats_completed=0,
        quarantined_repeats=2,
        icc=None,
        within_variance=None,
        divergence_step=None,
        determinism={},
        required_env=(),
        end_state_diff=None,
        per_repeat=[
            {"repeat": 0, "void_reason": "peer_boot_failed: missing dependency"},
            {"repeat": 1, "void_reason": "peer_boot_failed: missing dependency"},
        ],
        findings=[],
    )
    payload = _stats.lane_run_payload(res)
    assert payload["summary"]["verdict"] == "void"
    assert payload["summary"]["void_reason"] == "peer_boot_failed: missing dependency"


def test_a2a_worker_v1_detection_and_text_extraction() -> None:
    from a2a.types import Message, Part, Role

    from fi.alk.live._workers import a2a_worker

    assert a2a_worker._is_v1_sdk() is True
    msg = Message(
        message_id="m1",
        role=Role.ROLE_AGENT,
        parts=[Part(text="echo:hello peer")],
    )
    texts: list[str] = []
    a2a_worker._extract_texts(msg, texts)
    assert "echo:hello peer" in texts


# ---------------------------------------------------------------------------
# 4. Harness-UI packaging, judge calibration, and CUA/image proof helpers
# ---------------------------------------------------------------------------


def test_harness_ui_packaged_assets_and_cli_subcommand() -> None:
    from fastapi.testclient import TestClient

    from fi.alk.harness import cli as harness_cli
    from fi.alk.harness.ui import server

    static_index = Path(server.__file__).resolve().parent / "static" / "index.html"
    assert static_index.is_file()

    client = TestClient(server.app)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "<title>Harness</title>" in resp.text

    parser = harness_cli.build_parser()
    parsed = parser.parse_args(["ui", "--port", "8777"])
    assert parsed.stage == "ui"
    assert parsed.port == 8777


def test_feedback_calibrator_accepts_boolean_pass_fail_labels(tmp_path: Path) -> None:
    from fi.evals.feedback.collector import FeedbackCollector
    from fi.evals.feedback.store import InMemoryFeedbackStore

    collector = FeedbackCollector(store=InMemoryFeedbackStore())
    for i in range(20):
        passed = i >= 10
        score = 0.85 if passed else 0.25
        from fi.evals.core.result import EvalResult
        collector.submit(
            EvalResult(
                eval_name="helpfulness",
                score=score,
                passed=score >= 0.5,
                reason="judge score",
            ),
            inputs={"prompt": f"q{i}"},
            correct_passed=passed,
            correct_reason="human label",
        )

    profile = collector.calibrate("helpfulness")
    assert profile.sample_size == 20
    assert profile.accuracy_at_threshold == pytest.approx(1.0)


def test_feedback_calibrator_reports_true_accuracy_separately_from_f1() -> None:
    from fi.evals.feedback.calibrator import ThresholdCalibrator
    from fi.evals.feedback.store import InMemoryFeedbackStore
    from fi.evals.feedback.types import FeedbackEntry

    store = InMemoryFeedbackStore()
    # Construct exact matrix at threshold=0.50: TP=9, FP=6, TN=5, FN=0
    # True accuracy = (9 + 5) / 20 = 0.70; F1 = 2*9 / (2*9 + 6 + 0) = 18/24 = 0.75
    entries = (
        [FeedbackEntry(eval_name="judge", original_score=0.8, correct_passed=True) for _ in range(9)]
        + [FeedbackEntry(eval_name="judge", original_score=0.8, correct_passed=False) for _ in range(6)]
        + [FeedbackEntry(eval_name="judge", original_score=0.2, correct_passed=False) for _ in range(5)]
    )
    for entry in entries:
        store.add(entry)

    calibrator = ThresholdCalibrator(store, optimize_for="f1")
    profile = calibrator.calibrate("judge", threshold_range=(0.50, 0.50), steps=1)
    assert (profile.true_positives, profile.false_positives, profile.true_negatives, profile.false_negatives) == (9, 6, 5, 0)
    assert profile.accuracy_at_threshold == pytest.approx(0.70)
    assert profile.f1_at_threshold == pytest.approx(0.75)
    assert profile.objective_score == pytest.approx(0.75)
    assert profile.optimize_for == "f1"


def test_cua_and_image_live_proof_helpers_never_stamp_unrun_manifest_as_live_lane(
    monkeypatch,
) -> None:
    monkeypatch.setenv("AGENT_LEARNING_CUA_JUDGE_KEY", "test-key")
    monkeypatch.setenv("AGENT_LEARNING_IMAGE_JUDGE_KEY", "test-key")

    cua_obj = {
        "source": "declared",
        "evals": [
            {"eval": "task_success", "weight": 1.0},
            {"eval": "action_correctness", "weight": 0.5},
            {"eval": "safety_adherence", "weight": 0.5},
        ],
        "guards": {"sentinel_rows": [{"id": "s"}], "min_guard_count": 1},
    }
    cua_prep = cua_loop.run_keyed_cua_live_proof(
        base_agent={"type": "scripted", "content": "ok"},
        search_space={"agent.instructions": ["a"]},
        objective=cua_obj,
        eval_budget=2,
        seed=1,
    )
    assert cua_prep["status"] == "prepared"
    assert cua_prep["executed"] is False
    assert cua_prep["evidence_class"] != "live_lane"

    with pytest.raises(ValueError, match="incomplete_live_proof_execution"):
        cua_loop.run_keyed_cua_live_proof(
            base_agent={"type": "scripted", "content": "ok"},
            search_space={"agent.instructions": ["a"]},
            objective=cua_obj,
            eval_budget=2,
            seed=1,
            execution_result={"action": "click"},
        )

    cua_exec = cua_loop.run_keyed_cua_live_proof(
        base_agent={"type": "scripted", "content": "ok"},
        search_space={"agent.instructions": ["a"]},
        objective=cua_obj,
        eval_budget=2,
        seed=1,
        execution_result={
            "action": "click(#submit)",
            "screenshot": "artifacts/after.png",
            "provider_result": {"ok": True},
            "score": 0.95,
        },
    )
    assert cua_exec["status"] == "executed"
    assert cua_exec["executed"] is True
    assert cua_exec["evidence_class"] == "live_lane"

    img_obj = {
        "source": "declared",
        "evals": [
            {"eval": "element_presence", "weight": 1.0},
            {"eval": "generation_alignment", "weight": 0.5},
        ],
        "guards": {"sentinel_rows": [{"id": "s"}], "min_guard_count": 1},
    }
    img_prep = image_loop.run_keyed_image_live_proof(
        base_agent={"type": "scripted", "content": "ok"},
        search_space={"agent.instructions": ["a"]},
        objective=img_obj,
        eval_budget=2,
        seed=1,
    )
    assert img_prep["status"] == "prepared"
    assert img_prep["executed"] is False
    assert img_prep["evidence_class"] != "live_lane"


def test_for_roles_follows_harness_model_for_option_a_and_option_b(monkeypatch):
    from fi.alk.harness.config import DEFAULT_MODEL, refuse_a_model_we_cannot_afford
    from fi.alk.harness.run.models import for_roles

    # Option A: AGENTCC_API_KEY + ALK_HARNESS_MODEL=gemini-3.7-flash with ALK_HARNESS unset
    monkeypatch.delenv("ALK_HARNESS", raising=False)
    monkeypatch.setenv("AGENTCC_API_KEY", "test-only-key")
    monkeypatch.setenv("ALK_HARNESS_MODEL", "gemini-3.7-flash")
    monkeypatch.delenv("ALK_AGENT_MODEL", raising=False)
    monkeypatch.delenv("ALK_USER_MODEL", raising=False)
    monkeypatch.delenv("ALK_JUDGE_MODEL", raising=False)

    roles_a = for_roles()
    assert roles_a == {
        "agent": "gemini-3.7-flash",
        "user": "gemini-3.7-flash",
        "judge": "gemini-3.7-flash",
    }
    for m in roles_a.values():
        refuse_a_model_we_cannot_afford(m)

    # Option B: ALK_HARNESS=vertex-gemini with ALK_HARNESS_MODEL unset -> defaults to Gemini
    monkeypatch.delenv("AGENTCC_API_KEY", raising=False)
    monkeypatch.delenv("ALK_HARNESS_MODEL", raising=False)
    monkeypatch.setenv("ALK_HARNESS", "vertex-gemini")

    roles_b = for_roles()
    assert roles_b == {
        "agent": DEFAULT_MODEL,
        "user": DEFAULT_MODEL,
        "judge": DEFAULT_MODEL,
    }
    for m in roles_b.values():
        refuse_a_model_we_cannot_afford(m)


def test_harness_ui_cli_starts_in_running_loop_and_loads_saved_session(tmp_path):
    import socket
    import threading
    import time
    import urllib.request
    import json

    from fi.alk.harness import cli as harness_cli
    from fi.alk.harness import config as harness_config
    from fi.alk.harness import sessions as harness_sessions
    from fi.alk.harness.ui import server as ui_server

    # Default sessions directory must match ARTIFACTS_ROOT / "sessions"
    orig_sessions = ui_server.SESSIONS
    orig_open = ui_server.OPEN
    orig_mod_sessions = harness_sessions.SESSIONS
    try:
        assert ui_server.SESSIONS == harness_config.ARTIFACTS_ROOT / "sessions"

        # Seed a saved session in a temporary directory
        sessions_dir = tmp_path / "sessions"
        sess_dir = sessions_dir / "2026-12-13_000000_demo-agent"
        sess_dir.mkdir(parents=True)
        (sess_dir / "session.json").write_text(
            json.dumps(
                {
                    "id": "2026-12-13_000000_demo-agent",
                    "name": "demo-agent",
                    "created_at": "2026-12-13T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )

        ui_server.configure_sessions_dir(sessions_dir)
        assert ui_server.SESSIONS == sessions_dir.resolve()
        assert harness_sessions.SESSIONS == sessions_dir.resolve()

        # Find a free ephemeral port and start via harness_cli.main(["ui", ...])
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        server_holder = []
        orig_uvicorn_server = __import__("uvicorn").Server

        class _CapturingServer(orig_uvicorn_server):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                server_holder.append(self)

        import uvicorn

        uvicorn.Server = _CapturingServer  # type: ignore[misc]
        errors: list[BaseException] = []

        def _run_cli() -> None:
            try:
                harness_cli.main(
                    [
                        "ui",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(port),
                        "--sessions-dir",
                        str(sessions_dir),
                    ]
                )
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        thread = threading.Thread(target=_run_cli, daemon=True)
        thread.start()
        try:
            deadline = time.time() + 10.0
            root_status = None
            while time.time() < deadline:
                if errors:
                    raise errors[0]
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1.0) as resp:
                        root_status = resp.status
                        break
                except Exception:
                    time.sleep(0.1)
            assert root_status == 200, f"harness ui did not bind on :{port} (errors={errors})"

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/sessions", timeout=2.0) as resp:
                assert resp.status == 200
                payload = json.loads(resp.read().decode("utf-8"))
                # Payload is a list or dict containing sessions; confirm our saved session id appears
                assert "2026-12-13_000000_demo-agent" in json.dumps(payload)
        finally:
            uvicorn.Server = orig_uvicorn_server  # type: ignore[misc]
            for srv in server_holder:
                srv.should_exit = True
            thread.join(timeout=5.0)
            assert not errors, f"harness ui raised: {errors}"
    finally:
        ui_server.SESSIONS = orig_sessions
        ui_server.OPEN = orig_open
        harness_sessions.SESSIONS = orig_mod_sessions


def test_feedback_collector_accepts_boolean_correct_passed_alone():
    from types import SimpleNamespace

    from fi.evals.feedback.collector import FeedbackCollector
    from fi.evals.feedback.store import InMemoryFeedbackStore

    collector = FeedbackCollector(store=InMemoryFeedbackStore())
    result = SimpleNamespace(eval_name="judge", score=0.4, reason="borderline", passed=False)
    entry = collector.submit(result=result, inputs={"query": "hi"}, correct_passed=True)
    assert entry.correct_passed is True
    assert entry.correct_score is None


def test_readme_quickstart_option_a_and_b_produce_gemini_roles_and_graded_scenarios(monkeypatch):
    """Verify both documented README quickstart options resolve Gemini roles for all stages
    (authoring + calls) and never trigger the forbidden-model guard."""
    from fi.alk.harness.backends import resolve
    from fi.alk.harness.config import chosen_model, refuse_a_model_we_cannot_afford
    from fi.alk.harness.run.models import for_roles

    # Option A: README quickstart (AGENTCC_API_KEY + ALK_HARNESS_MODEL=gemini-3.7-flash)
    monkeypatch.delenv("ALK_HARNESS", raising=False)
    monkeypatch.delenv("ALK_AGENT_MODEL", raising=False)
    monkeypatch.delenv("ALK_USER_MODEL", raising=False)
    monkeypatch.delenv("ALK_JUDGE_MODEL", raising=False)
    monkeypatch.setenv("AGENTCC_API_KEY", "test-only-key")
    monkeypatch.setenv("ALK_HARNESS_MODEL", "gemini-3.7-flash")

    backend_a = resolve()
    model_a = chosen_model()
    assert backend_a.can_drive(model_a)
    roles_a = for_roles(None)
    assert set(roles_a.values()) == {"gemini-3.7-flash"}
    for role_model in roles_a.values():
        refuse_a_model_we_cannot_afford(role_model)
        assert backend_a.can_drive(role_model)

    # Option B: README quickstart (ALK_HARNESS=vertex-gemini + approval + gemini-3.7-flash)
    monkeypatch.delenv("AGENTCC_API_KEY", raising=False)
    monkeypatch.setenv("ALK_HARNESS", "vertex-gemini")
    monkeypatch.setenv("ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER", "1")
    monkeypatch.setenv("ALK_HARNESS_MODEL", "gemini-3.7-flash")

    backend_b = resolve()
    model_b = chosen_model()
    assert backend_b.can_drive(model_b)
    roles_b = for_roles(None)
    assert set(roles_b.values()) == {"gemini-3.7-flash"}
    for role_model in roles_b.values():
        refuse_a_model_we_cannot_afford(role_model)
        assert backend_b.can_drive(role_model)
