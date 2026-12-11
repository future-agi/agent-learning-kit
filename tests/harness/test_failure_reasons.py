from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import (
    authoring_runtime_validation,
    bundle_author_v2,
    credentials,
    generated_runtime,
)
from fi.alk.harness.diagnostics import (
    DiagnosticLocation,
    RepairOwner,
    UnsupportedTargetRefusal,
)
from fi.alk.harness.failure_reasons import (
    REASON_BUCKETS,
    REASON_OWNERS,
    FailureReason,
    ReasonCode,
    build_failure_cause_payload,
    classify_env_missing,
    classify_npm_lockfile,
    classify_python_version,
    find_pyproject_optional_dependency_line,
    normalize_unsupported_language,
    reason_of,
)
from fi.alk.harness.process_runtime import ProcessRuntimeError
from fi.alk.harness.repair_controller import RepairBudgets, RepairController


def test_every_reason_code_has_bucket_and_owner() -> None:
    assert set(REASON_BUCKETS) == set(ReasonCode)
    assert set(REASON_OWNERS) == set(ReasonCode)
    for code in ReasonCode:
        assert REASON_BUCKETS[code] in {
            "outside_scope",
            "user_actionable",
            "platform_internal",
        }
        assert isinstance(REASON_OWNERS[code], RepairOwner)


def test_error_classes_store_keyword_only_reason() -> None:
    reason = FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=("agent/main.py", "agent/server.py"),
    )

    bundle_err = bundle_author_v2.BundleAuthorError("ambiguous", reason=reason)
    gen_err = generated_runtime.GeneratedRuntimeError("ambiguous", reason=reason)
    val_err = authoring_runtime_validation.RuntimeValidationError(
        "environment", "ambiguous", reason=reason
    )
    proc_err = ProcessRuntimeError(
        "depends_on", "depends_on_timeout", "timed out", reason=reason
    )

    for exc in (bundle_err, gen_err, val_err, proc_err):
        assert exc.reason == reason
        assert reason_of(exc) == reason


def test_reason_of_falls_back_to_closed_prefix_and_refuses_unknown_prefixes() -> None:
    known = RuntimeError("runtime_language_unsupported: go.mod only")
    parsed = reason_of(known)
    assert parsed == FailureReason(
        code=ReasonCode.RUNTIME_LANGUAGE_UNSUPPORTED,
        owner=RepairOwner.UNSUPPORTED,
        candidates=("Go",),
    )

    missing_env = RuntimeError("runtime_env_var_missing: AMAP_API_KEY is not set")
    assert reason_of(missing_env) == FailureReason(
        code=ReasonCode.RUNTIME_ENV_VAR_MISSING,
        owner=RepairOwner.SOURCE,
        candidates=("AMAP_API_KEY",),
    )

    chat_refusal = RuntimeError("unsupported_chat_ingress: interactive repl")
    assert reason_of(chat_refusal) == FailureReason(
        code=ReasonCode.UNSUPPORTED_CHAT_INGRESS,
        owner=RepairOwner.UNSUPPORTED,
    )

    # Unknown prefixes, bare strings without ": ", and mid-text codes are rejected.
    assert reason_of(RuntimeError("totally_made_up_code: details")) is None
    assert reason_of(RuntimeError("runtime_language_unsupported")) is None
    assert (
        reason_of(RuntimeError("wrapper: runtime_language_unsupported: nested")) is None
    )
    assert reason_of(RuntimeError("plain free text failure")) is None


def test_reason_of_walks_explicit_cause_chain_for_structured_reason() -> None:
    inner_reason = FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=("a.py", "b.py"),
    )
    inner = generated_runtime.GeneratedRuntimeError("ambiguous", reason=inner_reason)
    try:
        try:
            raise inner
        except generated_runtime.GeneratedRuntimeError as exc:
            raise RuntimeError("outer wrapper without prefix") from exc
    except RuntimeError as outer:
        assert reason_of(outer) == inner_reason


@pytest.mark.parametrize(
    "stderr",
    [
        "Traceback (most recent call last):\n  File 'trip_planner/tools.py', line 18\nKeyError: 'AMAP_API_KEY'\n",
        'KeyError: "AMAP_API_KEY"',
        "RuntimeError: Missing environment variable: AMAP_API_KEY",
        "ValueError: AMAP_API_KEY is not set in environment",
    ],
)
def test_classify_env_missing_positive_cases_with_locations(stderr: str) -> None:
    loc = DiagnosticLocation(source_path="trip_planner/tools.py", line=18)
    reason = classify_env_missing(
        stderr,
        ["AMAP_API_KEY", "OPENAI_API_KEY"],
        locations={"AMAP_API_KEY": (loc,)},
    )
    assert reason == FailureReason(
        code=ReasonCode.RUNTIME_ENV_VAR_MISSING,
        owner=RepairOwner.SOURCE,
        candidates=("AMAP_API_KEY",),
        evidence=(loc,),
    )


def test_classify_env_missing_with_discover_credentials_manifest(
    tmp_path: Path,
) -> None:
    tools_dir = tmp_path / "trip_planner"
    tools_dir.mkdir()
    (tools_dir / "tools.py").write_text(
        "import os\nKEY = os.environ['AMAP_API_KEY']\n",
        encoding="utf-8",
    )
    manifest = credentials.discover_credentials(tmp_path)

    reason = classify_env_missing(
        "KeyError: 'AMAP_API_KEY'\nAuthorization: Bearer sk-my-anthropic-api-key-1234567890abcdef",
        manifest,
        source_root=tmp_path,
    )
    assert reason is not None
    assert reason.code is ReasonCode.RUNTIME_ENV_VAR_MISSING
    assert reason.owner is RepairOwner.SOURCE
    assert reason.candidates == ("AMAP_API_KEY",)
    assert reason.evidence == (
        DiagnosticLocation(source_path="trip_planner/tools.py", line=2),
    )
    assert "sk-my-anthropic-api-key" not in str(reason)

    # String "path:line" locations are also accepted.
    str_reason = classify_env_missing(
        "AMAP_API_KEY is not set",
        {"AMAP_API_KEY": ["trip_planner/tools.py:18", "sdk:openai"]},
    )
    assert str_reason is not None
    assert str_reason.evidence == (
        DiagnosticLocation(source_path="trip_planner/tools.py", line=18),
    )


def test_classify_env_missing_negative_and_rejects_secret_noise() -> None:
    # Undiscovered env var does not fire.
    assert classify_env_missing("KeyError: 'UNLISTED_KEY'", ["AMAP_API_KEY"]) is None

    # Secret-shaped noise in stderr never matches or leaks into evidence.
    noisy_stderr = (
        "KeyError: 'sk-my-anthropic-api-key'\n"
        "missing environment variable: sk-my-anthropic-api-key-0123456789abcdef\n"
        "sk-my-anthropic-api-key is not set\n"
    )
    assert (
        classify_env_missing(
            noisy_stderr,
            ["AMAP_API_KEY", "sk-my-anthropic-api-key"],
            locations={
                "AMAP_API_KEY": (
                    DiagnosticLocation(
                        source_path="sk-my-anthropic-api-key/bad.py", line=3
                    ),
                )
            },
        )
        is None
    )

    # Even when a valid env var matches, secret-shaped paths are stripped from evidence.
    reason = classify_env_missing(
        "KeyError: 'AMAP_API_KEY' near sk-my-anthropic-api-key-0123456789abcdef",
        {
            "AMAP_API_KEY": [
                ("sk-my-anthropic-api-key/config.py", 4),
                ("app/config.py", 12),
            ]
        },
    )
    assert reason is not None
    assert reason.evidence == (
        DiagnosticLocation(source_path="app/config.py", line=12),
    )
    assert "sk-my-anthropic-api-key" not in str(reason)


def test_classify_npm_lockfile_positive_and_negative() -> None:
    npm_ci_out = (
        "npm error code EUSAGE\n"
        "npm error `npm ci` can only install packages when your package.json and "
        "package-lock.json or npm-shrinkwrap.json are in sync.\n"
        "npm error Invalid: lock file's zod@3.22.0 does not satisfy zod@^3.23.0\n"
    )
    reason = classify_npm_lockfile(npm_ci_out)
    assert reason == FailureReason(
        code=ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC,
        owner=RepairOwner.SOURCE,
    )

    # Secret noise in log never appears in returned FailureReason.
    noisy = npm_ci_out + "\nTOKEN=sk-my-anthropic-api-key-0123456789abcdef\n"
    noisy_reason = classify_npm_lockfile(noisy)
    assert noisy_reason == reason
    assert "sk-my-anthropic-api-key" not in str(noisy_reason)

    # Negative cases.
    assert classify_npm_lockfile("npm ERR! code E404\n404 Not Found") is None
    assert classify_npm_lockfile("npm ERR! code EUSAGE\nUnknown option --bogus") is None
    assert classify_npm_lockfile("") is None


def test_classify_python_version_positive_and_negative() -> None:
    loc = DiagnosticLocation(source_path="pyproject.toml", line=10)
    unsupported = classify_python_version(">=3.9,<3.11", evidence=(loc,))
    assert unsupported == FailureReason(
        code=ReasonCode.PYTHON_VERSION_UNSUPPORTED,
        owner=RepairOwner.SOURCE,
        evidence=(loc,),
    )

    assert classify_python_version("==3.10.*") == FailureReason(
        code=ReasonCode.PYTHON_VERSION_UNSUPPORTED,
        owner=RepairOwner.SOURCE,
    )
    assert classify_python_version("3.10") == FailureReason(
        code=ReasonCode.PYTHON_VERSION_UNSUPPORTED,
        owner=RepairOwner.SOURCE,
    )
    assert classify_python_version(
        build_log=(
            "error: The current Python version (3.12.11) does not satisfy Python >=3.9,<3.11\n"
            "sk-my-anthropic-api-key-0123456789abcdef\n"
        )
    ) == FailureReason(
        code=ReasonCode.PYTHON_VERSION_UNSUPPORTED,
        owner=RepairOwner.SOURCE,
    )

    # Negative cases: compatible with _NATIVE_PYTHONS (3.11-3.14) or unrelated log.
    assert classify_python_version(">=3.10") is None
    assert classify_python_version(">=3.11") is None
    assert classify_python_version(">=3.10,<3.13") is None
    assert classify_python_version("3.12") is None
    assert (
        classify_python_version(build_log="ModuleNotFoundError: No module named 'foo'")
        is None
    )


def test_raise_sites_attach_typed_reasons(tmp_path: Path) -> None:
    # 1. generated_runtime_extra_omitted
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n'
        '[project.optional-dependencies]\nvoice = ["livekit-agents"]\n',
        encoding="utf-8",
    )
    with pytest.raises(generated_runtime.GeneratedRuntimeError) as extra_exc:
        generated_runtime.validate_local_install_extras(
            tmp_path,
            "pip install -e .[voice]",
            [],
        )
    assert extra_exc.value.reason == FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_EXTRA_OMITTED,
        owner=RepairOwner.SOURCE,
        candidates=("voice",),
        evidence=(DiagnosticLocation(source_path="pyproject.toml", line=5),),
    )

    # 2. generated_runtime_entrypoint_ambiguous (pyproject scripts, including untrusted keys)
    scripts_dir = tmp_path / "scripts_repo"
    scripts_dir.mkdir()
    (scripts_dir / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n'
        '[project.scripts]\nalpha = "pkg:a"\nbeta = "pkg:b"\n'
        '"~agent" = "pkg:c"\n"a\\\\b" = "pkg:d"\n".." = "pkg:e"\n"/abs" = "pkg:f"\n',
        encoding="utf-8",
    )
    with pytest.raises(generated_runtime.GeneratedRuntimeError) as scripts_exc:
        generated_runtime._python_command(scripts_dir)
    assert "multiple pyproject scripts exist:" in str(scripts_exc.value)
    assert scripts_exc.value.reason == FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=("alpha", "beta"),
    )

    # 3. generated_runtime_entrypoint_ambiguous (python files)
    py_dir = tmp_path / "py_repo"
    py_dir.mkdir()
    (py_dir / "agent.py").write_text(
        'if __name__ == "__main__":\n    pass\n', encoding="utf-8"
    )
    (py_dir / "main.py").write_text(
        'if __name__ == "__main__":\n    pass\n', encoding="utf-8"
    )
    with pytest.raises(generated_runtime.GeneratedRuntimeError) as py_exc:
        generated_runtime._python_command(py_dir)
    assert py_exc.value.reason == FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=("agent.py", "main.py"),
    )

    # 4. generated_runtime_entrypoint_ambiguous (node files)
    node_dir = tmp_path / "node_repo"
    node_dir.mkdir()
    (node_dir / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
    (node_dir / "index.js").write_text("console.log('a')\n", encoding="utf-8")
    (node_dir / "server.js").write_text("console.log('b')\n", encoding="utf-8")
    with pytest.raises(generated_runtime.GeneratedRuntimeError) as node_exc:
        generated_runtime._node_command(node_dir, "npm")
    assert node_exc.value.reason == FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=("index.js", "server.js"),
    )

    # 5. callback_entrypoint_ambiguous
    cb_dir = tmp_path / "cb_repo"
    cb_dir.mkdir()
    (cb_dir / "a.py").write_text(
        "def agent_callback(msg):\n    return msg\n", encoding="utf-8"
    )
    (cb_dir / "b.py").write_text(
        "def agent_callback(msg):\n    return msg\n", encoding="utf-8"
    )
    with pytest.raises(bundle_author_v2.BundleAuthorError) as cb_exc:
        bundle_author_v2._discover_callback_entrypoint(cb_dir)
    assert cb_exc.value.reason is not None
    assert cb_exc.value.reason.code is ReasonCode.CALLBACK_ENTRYPOINT_AMBIGUOUS
    assert cb_exc.value.reason.owner is RepairOwner.SOURCE
    assert cb_exc.value.reason.candidates == ("a:agent_callback", "b:agent_callback")

    # 6. runtime_language_unsupported
    with pytest.raises(bundle_author_v2.BundleAuthorError) as lang_exc:
        bundle_author_v2._plan_python(
            node_dir,
            name="agent",
            root=node_dir,
            entry=None,
            control=True,
            needs_secrets=False,
        )
    assert lang_exc.value.reason == FailureReason(
        code=ReasonCode.RUNTIME_LANGUAGE_UNSUPPORTED,
        owner=RepairOwner.UNSUPPORTED,
    )

    # 7. unsupported_chat_ingress & voice_transport_unsupported
    chat_err = authoring_runtime_validation._unsupported_chat_ingress_error(
        UnsupportedTargetRefusal(evidence_paths=("repl.py",), reason="interactive repl")
    )
    assert chat_err.reason == FailureReason(
        code=ReasonCode.UNSUPPORTED_CHAT_INGRESS,
        owner=RepairOwner.UNSUPPORTED,
        evidence=(DiagnosticLocation(source_path="repl.py", line=1),),
    )
    voice_err = authoring_runtime_validation.unsupported_voice_transport_error(
        UnsupportedTargetRefusal(evidence_paths=("bot.py",), reason="pipecat transport")
    )
    assert voice_err.reason == FailureReason(
        code=ReasonCode.VOICE_TRANSPORT_UNSUPPORTED,
        owner=RepairOwner.UNSUPPORTED,
        evidence=(DiagnosticLocation(source_path="bot.py", line=1),),
    )


def test_repair_exhaustion_preserves_last_error_reason_or_defaults_to_repair_exhausted(
    tmp_path: Path,
) -> None:
    source = tmp_path / "src"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "agent.py").write_text("print('hi')\n", encoding="utf-8")
    job = SimpleNamespace(
        metadata={"generic_harness_v1": True},
        scenario_count=1,
        source=SimpleNamespace(kind=SimpleNamespace(value="local")),
        agent=SimpleNamespace(mode=None),
    )

    # Case 1: last_error has no typed reason -> falls back to REPAIR_EXHAUSTED (AUTHORING).
    async def always_fail_untyped(_job, _source, _authoring):
        raise authoring_runtime_validation.RuntimeValidationError(
            "environment", "unclassified failure"
        )

    async def noop_repair(_phase, _guidance, *_args, **_kwargs):
        (authoring / "marker.txt").write_text(
            str(len(list(authoring.iterdir()))), encoding="utf-8"
        )
        return 0

    zero_budget_controller = RepairController(
        RepairBudgets(
            compiler_candidates=0,
            runtime_patches=0,
            environment_patches=0,
            scenario_patches=0,
            infrastructure_retries_per_candidate=0,
            held_case_rounds=0,
        )
    )

    # Force exhaustion without REJECT by injecting a controller that always asks to recompile.
    class _LoopingController(RepairController):
        def __init__(self) -> None:
            super().__init__(zero_budget_controller.budgets)

        def decide(self, observation, *_args, **_kwargs):  # type: ignore[override]
            from fi.alk.harness.repair_controller import RepairAction

            return self._decision(
                observation,
                RepairAction.RECOMPILE,
                "force loop exhaustion",
                observation.diagnostics,
            )

    with pytest.raises(authoring_runtime_validation.RuntimeValidationError) as exc1:
        asyncio.run(
            authoring_runtime_validation.validate_and_repair(
                job,
                source,
                authoring,
                validate=always_fail_untyped,
                repair=noop_repair,
                controller=_LoopingController(),
            )
        )
    assert exc1.value.reason == FailureReason(
        code=ReasonCode.REPAIR_EXHAUSTED,
        owner=RepairOwner.AUTHORING,
    )

    # Case 2: last_error carries a typed reason -> exhaustion preserves it.
    carried = FailureReason(
        code=ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC,
        owner=RepairOwner.SOURCE,
    )

    async def always_fail_typed(_job, _source, _authoring):
        raise authoring_runtime_validation.RuntimeValidationError(
            "environment", "npm ci failed", reason=carried
        )

    with pytest.raises(authoring_runtime_validation.RuntimeValidationError) as exc2:
        asyncio.run(
            authoring_runtime_validation.validate_and_repair(
                job,
                source,
                authoring,
                validate=always_fail_typed,
                repair=noop_repair,
                controller=_LoopingController(),
            )
        )
    assert exc2.value.reason == carried

    # Case 3: attempts 1-2 fail with a typed reason, attempt 3 succeeds and triggers a
    # held-case rewrite on the final iteration -> stale earlier reason is NOT reused;
    # exhaustion yields REPAIR_EXHAUSTED.
    calls = {"n": 0}

    async def fail_twice_then_pass(_job, _source, _authoring):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise authoring_runtime_validation.RuntimeValidationError(
                "environment",
                "dep crashed",
                reason=FailureReason(
                    code=ReasonCode.COMPOSE_DEPENDENCY_EXITED,
                    owner=RepairOwner.SOURCE,
                ),
            )
        return 1

    class _HeldLoopController(RepairController):
        def __init__(self) -> None:
            super().__init__(
                RepairBudgets(
                    compiler_candidates=0,
                    runtime_patches=0,
                    environment_patches=0,
                    scenario_patches=1,
                    infrastructure_retries_per_candidate=0,
                    held_case_rounds=1,
                )
            )

        def decide(self, observation, *_args, **_kwargs):  # type: ignore[override]
            from fi.alk.harness.repair_controller import RepairAction

            return self._decision(
                observation,
                RepairAction.RECOMPILE,
                "force loop exhaustion after pass",
                observation.diagnostics,
            )

    import fi.alk.harness.authoring_runtime_validation as arv
    import fi.alk.harness.scenario_tools as scenario_tools

    orig_read_held = arv.read_held
    orig_rewrite = arv._rewrite_held_cases
    orig_write_yield = arv.write_yield
    orig_yield_line = arv.yield_line
    orig_proof_inputs = arv.proof_inputs
    orig_mark_replay = arv.mark_replay
    orig_load_scenarios = scenario_tools.load_scenarios
    try:
        arv.read_held = lambda _a, budget=0: (
            {"s1": "bad"},
            {"runnable": 0, "held_cases": {"s1": "bad"}},
        )

        async def fake_rewrite(*_a, **_kw):
            return True

        arv._rewrite_held_cases = fake_rewrite
        arv.write_yield = lambda *_a, **_kw: None
        arv.yield_line = lambda *_a, **_kw: "ok"
        arv.proof_inputs = lambda *_a, **_kw: {}
        arv.mark_replay = lambda *_a, **_kw: None
        scenario_tools.load_scenarios = lambda *_a, **_kw: []

        # decision_bound=2 + held_case_rounds=1 -> 3 iterations total:
        # iter 0 & 1 fail with COMPOSE_DEPENDENCY_EXITED -> RECOMPILE;
        # iter 2 passes -> last_error reset to None -> held rewrite continues -> loop ends.
        with pytest.raises(arv.RuntimeValidationError) as exc3:
            asyncio.run(
                arv.validate_and_repair(
                    job,
                    source,
                    authoring,
                    validate=fail_twice_then_pass,
                    repair=noop_repair,
                    controller=_HeldLoopController(),
                )
            )
    finally:
        arv.read_held = orig_read_held
        arv._rewrite_held_cases = orig_rewrite
        arv.write_yield = orig_write_yield
        arv.yield_line = orig_yield_line
        arv.proof_inputs = orig_proof_inputs
        arv.mark_replay = orig_mark_replay
        scenario_tools.load_scenarios = orig_load_scenarios

    assert calls["n"] == 3
    assert exc3.value.reason == FailureReason(
        code=ReasonCode.REPAIR_EXHAUSTED,
        owner=RepairOwner.AUTHORING,
    )


def test_validation_classifier_wires_env_missing_npm_and_python_in_production(
    tmp_path: Path,
) -> None:
    src = tmp_path / "repo"
    (src / "trip_planner").mkdir(parents=True)
    (src / "trip_planner" / "tools.py").write_text(
        "import os\n\ndef load():\n    return os.environ['AMAP_API_KEY']\n",
        encoding="utf-8",
    )

    # Startup crash with KeyError for a discovered env var upgrades to RUNTIME_ENV_VAR_MISSING
    # with real path:line evidence.
    crash = authoring_runtime_validation.RuntimeValidationError(
        "runtime",
        "depends_on/spawn_failed (agent): exited before ready; KeyError: 'AMAP_API_KEY'",
        reason=FailureReason(
            code=ReasonCode.AGENT_CRASHED_ON_START,
            owner=RepairOwner.AGENT,
        ),
    )
    classified_env = authoring_runtime_validation._classify_validation_reason(
        crash, source=src
    )
    assert classified_env == FailureReason(
        code=ReasonCode.RUNTIME_ENV_VAR_MISSING,
        owner=RepairOwner.SOURCE,
        candidates=("AMAP_API_KEY",),
        evidence=(DiagnosticLocation(source_path="trip_planner/tools.py", line=4),),
    )

    # npm ci lockfile error classifies when reason is absent.
    npm_err = authoring_runtime_validation.RuntimeValidationError(
        "runtime",
        "build/build_failed: npm error code EUSAGE; package.json and package-lock.json are not in sync",
    )
    assert authoring_runtime_validation._classify_validation_reason(
        npm_err, source=src
    ) == FailureReason(
        code=ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC,
        owner=RepairOwner.SOURCE,
    )

    # Python requires-python mismatch classifies when reason is absent.
    py_err = authoring_runtime_validation.RuntimeValidationError(
        "runtime",
        "error: The current Python version (3.12.11) does not satisfy Python >=3.9,<3.11",
    )
    assert authoring_runtime_validation._classify_validation_reason(
        py_err, source=src
    ) == FailureReason(
        code=ReasonCode.PYTHON_VERSION_UNSUPPORTED,
        owner=RepairOwner.SOURCE,
    )


def test_extra_omitted_evidence_scopes_to_optional_dependencies_section(
    tmp_path: Path,
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "voice-demo"\nversion = "0.1.0"\n'
        '[project.optional-dependencies]\nvoice = ["livekit-agents"]\n',
        encoding="utf-8",
    )
    with pytest.raises(generated_runtime.GeneratedRuntimeError) as excinfo:
        generated_runtime.validate_local_install_extras(
            tmp_path,
            "pip install -e .[voice]",
            [],
        )
    assert excinfo.value.reason == FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_EXTRA_OMITTED,
        owner=RepairOwner.SOURCE,
        candidates=("voice",),
        evidence=(DiagnosticLocation(source_path="pyproject.toml", line=5),),
    )

    # Quoted key & PEP 503 canonical matching inside [project.optional-dependencies].
    quoted = tmp_path / "quoted_pyproject.toml"
    quoted.write_text(
        '[project]\nname = "voice-agent-app"\n'
        "[project.optional-dependencies]\n"
        '"voice_agent" = ["livekit-agents"]\n',
        encoding="utf-8",
    )
    assert find_pyproject_optional_dependency_line(quoted, "voice-agent") == 4

    # Key appearing only outside [project.optional-dependencies] falls back to header line.
    other_section = tmp_path / "other_section.toml"
    other_section.write_text(
        '[project]\nname = "voice-demo"\n'
        "[project.optional-dependencies]\n"
        'dev = ["pytest"]\n'
        "[tool.custom]\n"
        "voice = true\n",
        encoding="utf-8",
    )
    assert find_pyproject_optional_dependency_line(other_section, "voice") == 3


def test_reason_of_strips_exception_class_prefixes_and_classifies_alembic_unsupported() -> (
    None
):
    detail = (
        "source_schema_alembic_unsupported: "
        "migrations/versions/0001_initial.py:35: unsupported expression in upgrade()"
    )
    expected = FailureReason(
        code=ReasonCode.SOURCE_SCHEMA_UNSUPPORTED,
        owner=RepairOwner.UNSUPPORTED,
        evidence=(
            DiagnosticLocation(
                source_path="migrations/versions/0001_initial.py", line=35
            ),
        ),
    )

    class AlembicSchemaUnsupported(bundle_author_v2.BundleAuthorError):
        pass

    alembic_wrapped = authoring_runtime_validation.RuntimeValidationError(
        "environment",
        f"AlembicSchemaUnsupported: {detail}",
    )
    bundle_wrapped = authoring_runtime_validation.RuntimeValidationError(
        "environment",
        f"BundleAuthorError: {detail}",
    )
    bundle_direct = bundle_author_v2.BundleAuthorError(detail)
    subclass_direct = AlembicSchemaUnsupported(detail)
    direct_canonical = bundle_author_v2.BundleAuthorError(
        "source_schema_unsupported: "
        "migrations/versions/0001_initial.py:35: unsupported expression in upgrade()"
    )

    for exc in (
        alembic_wrapped,
        bundle_wrapped,
        bundle_direct,
        subclass_direct,
        direct_canonical,
    ):
        assert reason_of(exc) == expected

    # Missing source-owned Postgres schema also maps to outside_scope source_schema_unsupported.
    missing_schema = authoring_runtime_validation.RuntimeValidationError(
        "environment",
        "BundleAuthorError: generic_pipeline_source_schema_required: "
        "no source-owned PostgreSQL schema found",
    )
    assert reason_of(missing_schema) == FailureReason(
        code=ReasonCode.SOURCE_SCHEMA_UNSUPPORTED,
        owner=RepairOwner.UNSUPPORTED,
    )

    # Verify serialized C1 v2 payload carries the typed reason and portable evidence.
    payload = build_failure_cause_payload(
        None, reason_of(alembic_wrapped), kit_version="0.3.8"
    )
    assert payload["reason"] == {
        "code": "source_schema_unsupported",
        "owner": "unsupported",
        "candidates": [],
    }
    assert payload["evidence"] == [
        {"path": "migrations/versions/0001_initial.py", "line": 35}
    ]

    # Unsafe absolute paths in Alembic error text are stripped from evidence.
    abs_exc = authoring_runtime_validation.RuntimeValidationError(
        "environment",
        "AlembicSchemaUnsupported: source_schema_alembic_unsupported: "
        "/etc/passwd:35: unsupported expression in upgrade()",
    )
    assert reason_of(abs_exc) == FailureReason(
        code=ReasonCode.SOURCE_SCHEMA_UNSUPPORTED,
        owner=RepairOwner.UNSUPPORTED,
    )

    # Generic <ExceptionClass>: <ReasonCode>: wrapping works for any subclass prefix
    # and populates candidates=(lang,) for RUNTIME_LANGUAGE_UNSUPPORTED.
    wrapped_lang = authoring_runtime_validation.RuntimeValidationError(
        "environment",
        "BundleAuthorError: runtime_language_unsupported: go.mod only",
    )
    assert reason_of(wrapped_lang) == FailureReason(
        code=ReasonCode.RUNTIME_LANGUAGE_UNSUPPORTED,
        owner=RepairOwner.UNSUPPORTED,
        candidates=("Go",),
    )
    assert normalize_unsupported_language("rust") == "Rust"
    assert normalize_unsupported_language("Cargo.toml") == "Rust"
    assert normalize_unsupported_language("process lane supports Python") is None

    wrapped_extra = authoring_runtime_validation.RuntimeValidationError(
        "environment",
        "CustomSubclassError: generated_runtime_extra_omitted: pyproject.toml requires voice",
    )
    assert reason_of(wrapped_extra) == FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_EXTRA_OMITTED,
        owner=RepairOwner.SOURCE,
    )

    # Non-exception prose / single words / ALL_CAPS / unknown codes remain rejected.
    assert reason_of(RuntimeError("Note: runtime_language_unsupported: nested")) is None
    assert (
        reason_of(RuntimeError("FOO_BAR: runtime_language_unsupported: nested")) is None
    )
    assert (
        reason_of(
            RuntimeError("AlembicSchemaUnsupported: totally_made_up_code: details")
        )
        is None
    )


def test_repair_reject_exhaustion_attaches_repair_exhausted_only_when_untyped(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.job import FailureCause

    source = tmp_path / "src"
    source.mkdir()
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (source / "agent.py").write_text("print('hi')\n", encoding="utf-8")
    (authoring / "contract.json").write_text("{}", encoding="utf-8")
    job = SimpleNamespace(
        metadata={"generic_harness_v1": True},
        scenario_count=1,
        source=SimpleNamespace(kind=SimpleNamespace(value="local"), subfolder=None),
        agent=SimpleNamespace(mode=None),
    )

    async def noop_repair(_phase: str, _guidance: str) -> int:
        return 0

    def _zero_budget_controller() -> RepairController:
        return RepairController(
            RepairBudgets(
                compiler_candidates=0,
                runtime_patches=0,
                environment_patches=0,
                scenario_patches=0,
                infrastructure_retries_per_candidate=0,
                held_case_rounds=0,
            )
        )

    # Case 1: budget-exhausted REJECT with reason=None and cause=None -> REPAIR_EXHAUSTED.
    async def fail_untyped(_job, _source, _authoring):
        raise authoring_runtime_validation.RuntimeValidationError(
            "environment", "unclassified setup failure"
        )

    with pytest.raises(authoring_runtime_validation.RuntimeValidationError) as exc1:
        asyncio.run(
            authoring_runtime_validation.validate_and_repair(
                job,
                source,
                authoring,
                validate=fail_untyped,
                repair=noop_repair,
                controller=_zero_budget_controller(),
            )
        )
    assert exc1.value.reason == FailureReason(
        code=ReasonCode.REPAIR_EXHAUSTED,
        owner=RepairOwner.AUTHORING,
    )

    # Case 2: budget-exhausted REJECT with v1 cause already set -> reason stays None.
    async def fail_with_cause(_job, _source, _authoring):
        raise authoring_runtime_validation.RuntimeValidationError(
            "environment",
            "egress blocked",
            cause=FailureCause.EGRESS_BLOCKED,
        )

    with pytest.raises(authoring_runtime_validation.RuntimeValidationError) as exc2:
        asyncio.run(
            authoring_runtime_validation.validate_and_repair(
                job,
                source,
                authoring,
                validate=fail_with_cause,
                repair=noop_repair,
                controller=_zero_budget_controller(),
            )
        )
    assert exc2.value.cause is FailureCause.EGRESS_BLOCKED
    assert exc2.value.reason is None
