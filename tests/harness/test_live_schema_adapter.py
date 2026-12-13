"""Tests for LiveSchemaAdapter registration, trigger matching, feature gating, and hook behavior."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import features, kit_adapt
from fi.alk.harness.authoring_runtime_validation import (
    RuntimeValidationError,
    validate_and_repair,
)
from fi.alk.harness.diagnostics import HarnessDiagnostic, HarnessStage
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.repair_controller import RepairController
from fi.alk.harness.source_schema import live
from fi.alk.harness.source_schema.live import (
    CAPTURED,
    CAPTURED_META,
    CaptureResult,
    LiveSchemaAdapter,
    MigrationTool,
)


def _job(alk_features: dict[str, bool] | None = None) -> HarnessJob:
    metadata: dict[str, Any] = {"generic_harness_v1": True}
    if alk_features is not None:
        metadata["alk_features"] = alk_features
    return HarnessJob.model_validate(
        {
            "job_id": "job-live-adapter",
            "run_id": "run-live-adapter",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "src-adapter"},
            "agent": {"connector": "auto", "secret_refs": {}},
            "scenario_count": 1,
            "metadata": metadata,
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )


def _ctx(
    tmp_path: Path,
    detail: str,
    *,
    job: HarnessJob | None = None,
    headroom: float | None = 300.0,
) -> kit_adapt.AdaptContext:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir(exist_ok=True)
    authoring.mkdir(exist_ok=True)

    async def _noop_validate(*_args: Any) -> Any:
        return None

    return kit_adapt.AdaptContext(
        job=job or _job({"live_schema": True}),
        source=source,
        authoring=authoring,
        exc=RuntimeValidationError("environment", detail),
        diagnostics=(),
        validate=_noop_validate,
        headroom=lambda: headroom,
    )


def test_live_schema_adapter_is_registered_with_feature() -> None:
    assert "live_schema" in features.FEATURES
    matching = [a for a in kit_adapt.ADAPTERS if a.name == "live_schema"]
    assert len(matching) == 1
    assert isinstance(matching[0], LiveSchemaAdapter)
    assert matching[0].feature == "live_schema"
    assert matching[0].requires_isolation is False


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        ("source_schema_alembic_unsupported: custom TypeDecorator", True),
        (
            "BundleAuthorError: source_schema_alembic_unsupported: custom TypeDecorator",
            True,
        ),
        (
            "AlembicSchemaUnsupported: source_schema_alembic_unsupported: "
            "migrations/versions/0001_initial.py:35: unsupported expression in upgrade()",
            True,
        ),
        (
            "RuntimeValidationError: AlembicSchemaUnsupported: source_schema_alembic_unsupported: "
            "migrations/versions/0001_initial.py:35: unsupported expression in upgrade()",
            True,
        ),
        (
            "generic_pipeline_source_schema_required: no source-owned PostgreSQL schema found",
            True,
        ),
        (
            "BundleAuthorError: generic_pipeline_source_schema_required: canonical World IR requires source-owned schema metadata",
            True,
        ),
        (
            "RuntimeValidationError: BundleAuthorError: generic_pipeline_source_schema_required: no source-owned PostgreSQL schema found",
            True,
        ),
        ("runtime_node_lock_required: two lockfiles found", False),
        ("build_failed: npm ci exited 1", False),
        ("AlembicSchemaUnsupported: unrelated_error: something else", False),
    ],
)
def test_live_schema_adapter_trigger_matching(
    tmp_path: Path, detail: str, expected: bool
) -> None:
    adapter = LiveSchemaAdapter()
    assert adapter.applies(_ctx(tmp_path, detail)) is expected


def test_live_schema_adapter_not_called_when_feature_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALK_FEATURES_FORCE_OFF", "1")
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)

    called = False

    def _forbid_capture(**_kwargs: Any) -> CaptureResult:
        nonlocal called
        called = True
        return CaptureResult("captured", MigrationTool.ALEMBIC, "ok")

    monkeypatch.setattr(live, "capture", _forbid_capture)
    ctx = _ctx(
        tmp_path,
        "source_schema_alembic_unsupported: custom TypeDecorator",
        job=_job({"live_schema": False}),
    )
    assert asyncio.run(kit_adapt.adapt(ctx)) is None
    assert called is False


def test_live_schema_adapter_returns_adapted_on_captured_and_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)

    def _fake_capture(**kwargs: Any) -> CaptureResult:
        authoring: Path = kwargs["authoring"]
        (authoring / CAPTURED).parent.mkdir(parents=True, exist_ok=True)
        (authoring / CAPTURED).write_text(
            "CREATE TABLE public.items (id integer PRIMARY KEY);\n", encoding="utf-8"
        )
        (authoring / CAPTURED_META).write_text("{}\n", encoding="utf-8")
        return CaptureResult("captured", MigrationTool.NUMBERED_SQL, "ok")

    monkeypatch.setattr(live, "capture", _fake_capture)
    ctx = _ctx(
        tmp_path,
        "source_schema_alembic_unsupported: custom TypeDecorator",
        job=_job({"live_schema": True}),
    )
    result = asyncio.run(kit_adapt.adapt(ctx))
    assert result == kit_adapt.Adapted("live_schema")
    out = capsys.readouterr().out
    assert "kit adaptation: live_schema captured numbered_sql ok" in out


def test_live_schema_adapter_failed_returns_none_and_reraises_original_through_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    def _fake_capture(**_kwargs: Any) -> CaptureResult:
        return CaptureResult("failed", MigrationTool.ALEMBIC, "tool_exit")

    monkeypatch.setattr(live, "capture", _fake_capture)

    original = RuntimeValidationError(
        "environment",
        "source_schema_alembic_unsupported: custom TypeDecorator",
        diagnostics=(
            HarnessDiagnostic.create(
                stage=HarnessStage.VALIDATING_ENVIRONMENT,
                component="test",
                code="unsupported_source_construct",
                message="custom TypeDecorator",
            ),
        ),
    )

    async def _validate(*_args: Any) -> Any:
        raise original

    async def _repair(*_args: Any) -> Any:
        pytest.fail("REJECT must not invoke model repair")

    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            validate_and_repair(
                _job({"live_schema": True}),
                source,
                authoring,
                validate=_validate,
                repair=_repair,
                controller=RepairController(),
            )
        )
    assert exc_info.value is original
    out = capsys.readouterr().out
    assert "kit adaptation: live_schema failed alembic tool_exit" in out


def test_live_schema_adapter_passes_deadline_and_cleans_work_after_capture_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)

    seen_work: list[Path] = []
    work_existed_inside: list[bool] = []
    seen_deadline: list[float | None] = []

    def _fake_capture(**kwargs: Any) -> CaptureResult:
        work: Path = kwargs["work"]
        seen_work.append(work)
        work_existed_inside.append(work.is_dir())
        seen_deadline.append(kwargs.get("deadline"))
        return CaptureResult("failed", MigrationTool.ALEMBIC, "tool_timeout")

    monkeypatch.setattr(live, "capture", _fake_capture)
    ctx = _ctx(
        tmp_path,
        "source_schema_alembic_unsupported: custom TypeDecorator",
        job=_job({"live_schema": True}),
        headroom=45.0,
    )
    assert asyncio.run(kit_adapt.adapt(ctx)) is None
    assert work_existed_inside == [True]
    assert seen_deadline[0] is not None
    assert not seen_work[0].exists()


def test_live_schema_adapter_fires_through_hook_on_alembic_schema_unsupported_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    def _fake_capture(**kwargs: Any) -> CaptureResult:
        auth: Path = kwargs["authoring"]
        (auth / CAPTURED).parent.mkdir(parents=True, exist_ok=True)
        (auth / CAPTURED).write_text(
            "CREATE TABLE public.items (id integer PRIMARY KEY);\n", encoding="utf-8"
        )
        (auth / CAPTURED_META).write_text('{"schema_version": 1}\n', encoding="utf-8")
        return CaptureResult("captured", MigrationTool.ALEMBIC, "ok")

    monkeypatch.setattr(live, "capture", _fake_capture)

    attempts = 0

    async def _validate(*_args: Any) -> int:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeValidationError(
                "environment",
                "AlembicSchemaUnsupported: source_schema_alembic_unsupported: "
                "migrations/versions/0001_initial.py:35: unsupported expression in upgrade()",
                diagnostics=(
                    HarnessDiagnostic.create(
                        stage=HarnessStage.VALIDATING_ENVIRONMENT,
                        component="test",
                        code="unsupported_source_construct",
                        message="unsupported expression in upgrade()",
                    ),
                ),
            )
        return 1

    async def _repair(*_args: Any) -> Any:
        pytest.fail("REJECT must not invoke model repair")

    outcome = asyncio.run(
        validate_and_repair(
            _job({"live_schema": True}),
            source,
            authoring,
            validate=_validate,
            repair=_repair,
            controller=RepairController(),
        )
    )
    assert isinstance(outcome, dict)
    assert attempts == 2
    out = capsys.readouterr().out
    assert "kit adaptation: live_schema captured alembic ok" in out
    assert "kit adaptation: live_schema applied" in out


class _Python310AsyncioTimeoutError(Exception):
    """`asyncio.TimeoutError` as Python 3.10 has it: a class of its own, which `except TimeoutError` does not catch."""


class _AsyncioAtDeadline:
    """`asyncio` with every `wait_for` already at its deadline, raising the TimeoutError of the Python it stands for.

    On Python 3.11+ that is the builtin TimeoutError. On 3.10 it is asyncio's own, a separate class; on this
    interpreter `asyncio.TimeoutError` is the builtin one, so a catch that names only the builtin would pass every
    other test here and still miss the deadline on a real 3.10."""

    def __init__(self, timeout_error: type[Exception]) -> None:
        self.TimeoutError = timeout_error

    async def wait_for(self, awaitable: Any, timeout: float | None) -> Any:
        # The work is never started: its coroutine is closed, so nothing runs and nothing is left unawaited.
        close = getattr(awaitable, "close", None)
        if callable(close):
            close()
        raise self.TimeoutError()

    def __getattr__(self, name: str) -> Any:
        if name in ("Barrier", "Runner", "TaskGroup", "Timeout", "timeout", "timeout_at"):
            raise AttributeError(name)
        return getattr(asyncio, name)


@pytest.mark.parametrize(
    "timeout_error",
    [TimeoutError, _Python310AsyncioTimeoutError],
    ids=["python311-plus", "python310"],
)
def test_live_schema_adapter_past_its_deadline_returns_none_and_logs_tool_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    timeout_error: type[Exception],
) -> None:
    """A capture past its deadline ends the adapter with the tool_timeout line on every supported Python, including
    3.10, where `asyncio.wait_for` raises asyncio's own TimeoutError rather than the builtin one."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(live, "_make_capture_work_dir", lambda _authoring: work)

    def _never_started(**_kwargs: Any) -> CaptureResult:
        pytest.fail("a capture past its deadline is never started")

    monkeypatch.setattr(live, "capture", _never_started)
    monkeypatch.setattr(live, "asyncio", _AsyncioAtDeadline(timeout_error))
    ctx = _ctx(tmp_path, "source_schema_alembic_unsupported: custom TypeDecorator")

    assert asyncio.run(LiveSchemaAdapter()(ctx)) is None
    out = capsys.readouterr().out
    assert "kit adaptation: live_schema failed - tool_timeout" in out
