"""Unit tests for browser determinism config parsing and runtime plumbing."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import browser_door, kit_browser
from fi.alk.harness import browser_runtime as br
from fi.alk.harness import process_runtime as pr
from fi.alk.harness.browser_environment import (
    BROWSER_DETERMINISM,
    BROWSER_DETERMINISM_INVALID,
    DeterminismConfig,
    SitesProblem,
    SurfaceConfig,
    determinism_config,
    job_failure,
    surface_config,
)
from fi.alk.harness.kit_browser import KitBrowser
from fi.alk.harness.url_gym.determinism import MAX_CAPTURE_EPOCH_MS, MAX_SEED

SAMPLE_EPOCH_MS = 1_765_238_400_000


def _det_problem(metadata: dict[str, Any]) -> SitesProblem:
    with pytest.raises(SitesProblem) as raised:
        determinism_config(metadata)
    return raised.value


# --- Parsing & validation ---


@pytest.mark.parametrize(
    "metadata", [None, {}, {BROWSER_DETERMINISM: None}, "not a mapping"]
)
def test_absent_or_null_determinism_returns_none(metadata: Any) -> None:
    assert determinism_config(metadata) is None
    cfg = surface_config(metadata)
    assert cfg.determinism is None


def test_valid_minimal_and_full_determinism_config() -> None:
    minimal = determinism_config(
        {BROWSER_DETERMINISM: {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": 1337}}
    )
    assert minimal == DeterminismConfig(
        capture_epoch_ms=SAMPLE_EPOCH_MS,
        seed=1337,
        timezone="UTC",
        locale="en-US",
        freeze_clock=False,
    )

    full = determinism_config(
        {
            BROWSER_DETERMINISM: {
                "capture_epoch_ms": SAMPLE_EPOCH_MS,
                "seed": 4242,
                "timezone": "America/New_York",
                "locale": "fr-FR",
                "freeze_clock": True,
            }
        }
    )
    assert full == DeterminismConfig(
        capture_epoch_ms=SAMPLE_EPOCH_MS,
        seed=4242,
        timezone="America/New_York",
        locale="fr-FR",
        freeze_clock=True,
    )


def test_valid_boundary_values_and_null_optional_defaults() -> None:
    bounds = determinism_config(
        {
            BROWSER_DETERMINISM: {
                "capture_epoch_ms": 0,
                "seed": 0,
                "timezone": None,
                "locale": None,
                "freeze_clock": None,
            }
        }
    )
    assert bounds == DeterminismConfig(
        capture_epoch_ms=0,
        seed=0,
        timezone="UTC",
        locale="en-US",
        freeze_clock=False,
    )

    upper = determinism_config(
        {
            BROWSER_DETERMINISM: {
                "capture_epoch_ms": MAX_CAPTURE_EPOCH_MS,
                "seed": MAX_SEED,
                "timezone": "America/Argentina/Buenos_Aires",
                "locale": "zh-Hans-CN",
                "freeze_clock": False,
            }
        }
    )
    assert upper == DeterminismConfig(
        capture_epoch_ms=MAX_CAPTURE_EPOCH_MS,
        seed=MAX_SEED,
        timezone="America/Argentina/Buenos_Aires",
        locale="zh-Hans-CN",
        freeze_clock=False,
    )


@pytest.mark.parametrize("bad_value", [[], "UTC", 42, True, False])
def test_non_mapping_determinism_raises_invalid(bad_value: Any) -> None:
    failure = _det_problem({BROWSER_DETERMINISM: bad_value}).failure
    assert failure.code == BROWSER_DETERMINISM_INVALID
    assert failure.retryable is False
    assert failure.details["reason"] == "not_a_mapping"


@pytest.mark.parametrize(
    "extra",
    [
        {"extra": 1},
        {"clock": "frozen"},
        {"prng_seed": 1337},
    ],
)
def test_unknown_keys_rejected(extra: dict[str, Any]) -> None:
    payload = {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": 1, **extra}
    failure = _det_problem({BROWSER_DETERMINISM: payload}).failure
    assert failure.code == BROWSER_DETERMINISM_INVALID
    assert failure.details["reason"] == "unknown_keys"
    assert set(extra).issubset(set(failure.details["keys"]))


@pytest.mark.parametrize(
    ("payload", "missing_field"),
    [
        ({}, "capture_epoch_ms"),
        ({"seed": 1}, "capture_epoch_ms"),
        ({"capture_epoch_ms": None, "seed": 1}, "capture_epoch_ms"),
        ({"capture_epoch_ms": SAMPLE_EPOCH_MS}, "seed"),
        ({"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": None}, "seed"),
    ],
)
def test_missing_required_fields_rejected(
    payload: dict[str, Any], missing_field: str
) -> None:
    failure = _det_problem({BROWSER_DETERMINISM: payload}).failure
    assert failure.code == BROWSER_DETERMINISM_INVALID
    assert failure.details["field"] == missing_field
    assert failure.details["reason"] == "required"


@pytest.mark.parametrize(
    "payload",
    [
        # bools rejected for int fields
        {"capture_epoch_ms": True, "seed": 1},
        {"capture_epoch_ms": False, "seed": 1},
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": True},
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": False},
        # wrong types for int fields
        {"capture_epoch_ms": "1765238400000", "seed": 1},
        {"capture_epoch_ms": 1_765_238_400_000.5, "seed": 1},
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": "1337"},
        # negative or out-of-range epoch / seed
        {"capture_epoch_ms": -1, "seed": 1},
        {"capture_epoch_ms": MAX_CAPTURE_EPOCH_MS + 1, "seed": 1},
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": -1},
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": MAX_SEED + 1},
        # unknown / non-IANA timezones
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": 1, "timezone": "PST"},
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": 1, "timezone": "GMT+5"},
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": 1, "timezone": "NotAReal/Zone"},
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": 1, "timezone": ""},
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": 1, "timezone": 123},
        # bad locales
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": 1, "locale": ""},
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": 1, "locale": "en_US"},
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": 1, "locale": "123"},
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": 1, "locale": 456},
        # JS injection strings in timezone and locale
        {
            "capture_epoch_ms": SAMPLE_EPOCH_MS,
            "seed": 1,
            "timezone": 'UTC"; process.exit(1); //',
        },
        {
            "capture_epoch_ms": SAMPLE_EPOCH_MS,
            "seed": 1,
            "timezone": "</script><script>alert(1)</script>",
        },
        {
            "capture_epoch_ms": SAMPLE_EPOCH_MS,
            "seed": 1,
            "timezone": "America/../../etc/passwd",
        },
        {
            "capture_epoch_ms": SAMPLE_EPOCH_MS,
            "seed": 1,
            "locale": 'en-US"; throw new Error(1); //',
        },
        # non-bool freeze_clock
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": 1, "freeze_clock": "true"},
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": 1, "freeze_clock": 1},
    ],
)
def test_invalid_determinism_params_raise_sites_problem(
    payload: dict[str, Any],
) -> None:
    metadata = {BROWSER_DETERMINISM: payload}
    failure = _det_problem(metadata).failure
    assert failure.code == BROWSER_DETERMINISM_INVALID
    assert failure.retryable is False
    assert job_failure(metadata) == failure


def test_surface_config_populates_determinism() -> None:
    cfg = surface_config(
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            BROWSER_DETERMINISM: {
                "capture_epoch_ms": SAMPLE_EPOCH_MS,
                "seed": 1337,
                "timezone": "Europe/London",
                "locale": "en-GB",
                "freeze_clock": True,
            },
        }
    )
    assert isinstance(cfg, SurfaceConfig)
    assert cfg.has_browser is True
    assert cfg.determinism == DeterminismConfig(
        capture_epoch_ms=SAMPLE_EPOCH_MS,
        seed=1337,
        timezone="Europe/London",
        locale="en-GB",
        freeze_clock=True,
    )


def test_read_surface_config_merges_bundle_and_job_determinism(tmp_path: Path) -> None:
    bundle_meta = {
        "simulated_sites": [{"host": "acme-docs.test", "capability": "site"}],
        BROWSER_DETERMINISM: {
            "capture_epoch_ms": SAMPLE_EPOCH_MS,
            "seed": 1337,
        },
    }
    cfg = br.read_surface_config(tmp_path, bundle_metadata=bundle_meta)
    assert cfg is not None
    assert cfg.determinism == DeterminismConfig(
        capture_epoch_ms=SAMPLE_EPOCH_MS,
        seed=1337,
        timezone="UTC",
        locale="en-US",
        freeze_clock=False,
    )

    # Job metadata overrides bundle metadata when both specify browser_determinism.
    (tmp_path / "job.json").write_text(
        json.dumps(
            {
                "metadata": {
                    BROWSER_DETERMINISM: {
                        "capture_epoch_ms": SAMPLE_EPOCH_MS + 1000,
                        "seed": 99,
                        "freeze_clock": True,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    overridden = br.read_surface_config(tmp_path, bundle_metadata=bundle_meta)
    assert overridden is not None
    assert overridden.determinism == DeterminismConfig(
        capture_epoch_ms=SAMPLE_EPOCH_MS + 1000,
        seed=99,
        timezone="UTC",
        locale="en-US",
        freeze_clock=True,
    )

    # Invalid browser_determinism fails the spawn loudly.
    (tmp_path / "job.json").write_text(
        json.dumps({"metadata": {BROWSER_DETERMINISM: {"seed": "bad"}}}),
        encoding="utf-8",
    )
    with pytest.raises(pr.ProcessRuntimeError) as raised:
        br.read_surface_config(tmp_path, bundle_metadata=bundle_meta)
    assert raised.value.code == "spawn_failed"


# --- Runtime plumbing: KitBrowser & kit_browser_factory ---


class _FakeBrowserSession:
    def __init__(
        self,
        directory: Path,
        *,
        events: list[Any],
        arm_error: Exception | None = None,
        **kwargs: Any,
    ) -> None:
        self.directory = directory
        self.kwargs = kwargs
        self.downloads_dir = directory / "downloads"
        self._events = events
        self._arm_error = arm_error

    def start(self) -> None:
        self._events.append("start")

    def arm_determinism(self, cfg: DeterminismConfig) -> None:
        self._events.append(("arm_determinism", cfg))
        if self._arm_error is not None:
            raise self._arm_error

    def reset(self) -> None:
        self._events.append("reset")

    def set_recorder(self, recorder: Any) -> None:
        self._events.append(("set_recorder", recorder))

    def close(self) -> None:
        self._events.append("close")


def _make_fake_session_cls(
    events: list[Any], *, arm_error: Exception | None = None
) -> type[_FakeBrowserSession]:
    class _Session(_FakeBrowserSession):
        def __init__(self, directory: Path, **kwargs: Any) -> None:
            super().__init__(directory, events=events, arm_error=arm_error, **kwargs)

    return _Session


def test_kit_browser_forwards_determinism_on_start_and_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[Any] = []
    monkeypatch.setattr(browser_door, "BrowserSession", _make_fake_session_cls(events))
    monkeypatch.setattr(kit_browser, "_playwright_mcp_enabled_by_env", lambda: False)
    det_cfg = DeterminismConfig(
        capture_epoch_ms=SAMPLE_EPOCH_MS,
        seed=1337,
        timezone="America/New_York",
        locale="en-US",
        freeze_clock=True,
    )
    kit = KitBrowser(
        binary="/opt/alk-chromium",
        sites=(),
        log=None,
        directory=tmp_path / "browser",
        state_path=tmp_path / "state.json",
        enable_adopted_shim=False,
        determinism=det_cfg,
    )
    try:
        assert kit.determinism == det_cfg
        kit.start()
        kit.reset()
    finally:
        kit.close()

    assert events == [
        "start",
        ("arm_determinism", det_cfg),
        "reset",
        ("arm_determinism", det_cfg),
        "close",
    ]


def test_kit_browser_without_determinism_does_not_arm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[Any] = []
    monkeypatch.setattr(browser_door, "BrowserSession", _make_fake_session_cls(events))
    monkeypatch.setattr(kit_browser, "_playwright_mcp_enabled_by_env", lambda: False)
    kit = KitBrowser(
        binary="/opt/alk-chromium",
        sites=(),
        log=None,
        directory=tmp_path / "browser",
        state_path=tmp_path / "state.json",
        enable_adopted_shim=False,
    )
    try:
        assert kit.determinism is None
        kit.start()
        kit.reset()
    finally:
        kit.close()

    assert events == ["start", "reset", "close"]


def test_kit_browser_start_closes_session_when_arm_determinism_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[Any] = []
    monkeypatch.setattr(
        browser_door,
        "BrowserSession",
        _make_fake_session_cls(events, arm_error=RuntimeError("cdp arm failed")),
    )
    monkeypatch.setattr(kit_browser, "_playwright_mcp_enabled_by_env", lambda: False)
    det_cfg = DeterminismConfig(capture_epoch_ms=SAMPLE_EPOCH_MS, seed=7)
    kit = KitBrowser(
        binary="/opt/alk-chromium",
        sites=(),
        log=None,
        directory=tmp_path / "browser",
        state_path=tmp_path / "state.json",
        enable_adopted_shim=False,
        determinism=det_cfg,
    )
    try:
        with pytest.raises(RuntimeError, match="cdp arm failed"):
            kit.start()
        assert kit.browser_session is None
    finally:
        kit.close()

    assert events == ["start", ("arm_determinism", det_cfg), "close"]


def test_kit_browser_factory_wires_surface_config_determinism(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[Any] = []
    monkeypatch.setattr(kit_browser, "chromium_binary", lambda: "/opt/alk-chromium")
    monkeypatch.setattr(kit_browser, "_playwright_mcp_enabled_by_env", lambda: False)
    monkeypatch.setattr(kit_browser, "shim_enabled_by_env", lambda: False)
    monkeypatch.setattr(browser_door, "BrowserSession", _make_fake_session_cls(events))

    det_cfg = DeterminismConfig(
        capture_epoch_ms=SAMPLE_EPOCH_MS,
        seed=2026,
        timezone="Asia/Tokyo",
        locale="ja-JP",
        freeze_clock=False,
    )
    surface_cfg = SurfaceConfig(
        allowed_sites=("acme-docs.test",),
        determinism=det_cfg,
    )
    context = SimpleNamespace(
        work_directory=tmp_path,
        user_resolver=lambda _name: None,
        require_declared_user=False,
        surface_config=surface_cfg,
        runner=pr.default_process_runner,
        chown=lambda path, uid, gid, dir_fd=None: None,
        simulated_sites=(("acme-docs.test", "site"),),
        browser_allowed_sites=("acme-docs.test",),
        site_host_aliases={},
        bundle_dir=None,
        retain_process_log=None,
        site_tls={},
    )
    make = br.kit_browser_factory(context)  # type: ignore[arg-type]
    browser = make(0, None)
    try:
        assert isinstance(browser, KitBrowser)
        assert browser.determinism == det_cfg
        browser.start()
        browser.reset()
    finally:
        browser.close()

    assert events == [
        "start",
        ("arm_determinism", det_cfg),
        "reset",
        ("arm_determinism", det_cfg),
        "close",
    ]

    # Without determinism in surface_config, KitBrowser receives determinism=None.
    plain_events: list[Any] = []
    monkeypatch.setattr(
        browser_door, "BrowserSession", _make_fake_session_cls(plain_events)
    )
    plain_context = SimpleNamespace(
        **{
            **context.__dict__,
            "surface_config": SurfaceConfig(allowed_sites=("acme-docs.test",)),
            "site_tls": {},
        }
    )
    plain_make = br.kit_browser_factory(plain_context)  # type: ignore[arg-type]
    plain_browser = plain_make(1, None)
    try:
        assert isinstance(plain_browser, KitBrowser)
        assert plain_browser.determinism is None
        plain_browser.start()
        plain_browser.reset()
    finally:
        plain_browser.close()

    assert plain_events == ["start", "reset", "close"]
