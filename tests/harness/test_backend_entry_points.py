"""Unit and dist-info entry-point tests for harness backend plugin discovery."""

from __future__ import annotations

import importlib
import sys
from importlib.metadata import EntryPoint
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import backends


def _install_fake_dist(
    tmp_path: Path,
    *,
    dist_name: str,
    module_name: str,
    module_code: str,
    entry_points_text: str,
) -> Path:
    site = tmp_path / f"site_{dist_name}"
    site.mkdir(parents=True, exist_ok=True)
    (site / f"{module_name}.py").write_text(module_code, encoding="utf-8")
    dist_info = site / f"{dist_name}-0.1.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: 0.1.0\n",
        encoding="utf-8",
    )
    (dist_info / "entry_points.txt").write_text(entry_points_text, encoding="utf-8")
    return site


@pytest.fixture(autouse=True)
def _clean_live_backends(monkeypatch: pytest.MonkeyPatch):
    saved_live = dict(backends._LIVE)
    saved_loaders = dict(backends._LOADERS)
    monkeypatch.delenv("ALK_HARNESS", raising=False)
    monkeypatch.delenv("ALK_HARNESS_MODEL", raising=False)
    try:
        yield
    finally:
        backends._LIVE.clear()
        backends._LIVE.update(saved_live)
        backends._LOADERS.clear()
        backends._LOADERS.update(saved_loaders)


def test_dist_info_entry_point_discovers_lazily_and_resolves_via_alk_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module_name = "alk_ep_lazy_plugin_mod"
    site = _install_fake_dist(
        tmp_path,
        dist_name="alk_ep_lazy_plugin",
        module_name=module_name,
        module_code=(
            "class LazyPluginBackend:\n"
            "    name = 'lazy-plugin'\n"
            "    default_model = 'plugin-model-1'\n"
            "    def can_drive(self, model: str) -> bool:\n"
            "        return model.startswith('plugin-')\n"
            "    def create(self, spec):\n"
            "        raise NotImplementedError\n"
        ),
        entry_points_text=(
            f"[{backends.BACKEND_ENTRY_POINT_GROUP}]\n"
            f"lazy-plugin = {module_name}:LazyPluginBackend\n"
        ),
    )
    monkeypatch.syspath_prepend(str(site))
    importlib.invalidate_caches()
    sys.modules.pop(module_name, None)

    try:
        # Discovery lists the backend without importing the plugin module.
        assert "lazy-plugin" in backends.backend_names()
        assert module_name not in sys.modules

        monkeypatch.setenv("ALK_HARNESS", "lazy-plugin")
        monkeypatch.setenv("ALK_HARNESS_MODEL", "plugin-model-2")
        resolved = backends.resolve()
        assert resolved.name == "lazy-plugin"
        assert resolved.default_model == "plugin-model-1"
        assert module_name in sys.modules

        # Incompatible model still fails loudly.
        monkeypatch.setenv("ALK_HARNESS_MODEL", "other-vendor-model")
        with pytest.raises(ValueError, match="cannot drive model"):
            backends.resolve()
    finally:
        sys.modules.pop(module_name, None)


def test_entry_point_factory_function_target_supported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module_name = "alk_ep_factory_plugin_mod"
    site = _install_fake_dist(
        tmp_path,
        dist_name="alk_ep_factory_plugin",
        module_name=module_name,
        module_code=(
            "class _FactoryBackend:\n"
            "    name = 'factory-plugin'\n"
            "    default_model = 'factory-v1'\n"
            "    def can_drive(self, model: str) -> bool:\n"
            "        return True\n"
            "    def create(self, spec):\n"
            "        raise NotImplementedError\n"
            "\n"
            "def build_backend():\n"
            "    return _FactoryBackend()\n"
        ),
        entry_points_text=(
            f"[{backends.BACKEND_ENTRY_POINT_GROUP}]\n"
            f"factory-plugin = {module_name}:build_backend\n"
        ),
    )
    monkeypatch.syspath_prepend(str(site))
    importlib.invalidate_caches()
    sys.modules.pop(module_name, None)

    try:
        resolved = backends.resolve("factory-plugin")
        assert resolved.name == "factory-plugin"
        assert resolved.default_model == "factory-v1"
    finally:
        sys.modules.pop(module_name, None)


def test_duplicate_entry_point_names_raise_actionable_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    group = backends.BACKEND_ENTRY_POINT_GROUP
    dup_eps = [
        EntryPoint(name="acme-backend", value="pkg_a:BackendA", group=group),
        EntryPoint(name="ACME-BACKEND", value="pkg_b:BackendB", group=group),
    ]
    monkeypatch.setattr(
        backends.importlib.metadata, "entry_points", lambda *, group: dup_eps
    )

    with pytest.raises(ValueError, match="duplicate harness backend entry point"):
        backends.backend_names()


def test_entry_point_colliding_with_builtin_backend_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    group = backends.BACKEND_ENTRY_POINT_GROUP
    collision = [EntryPoint(name="claude", value="rogue_pkg:FakeClaude", group=group)]
    monkeypatch.setattr(
        backends.importlib.metadata, "entry_points", lambda *, group: collision
    )

    with pytest.raises(ValueError, match="conflicts with an existing harness backend"):
        backends.resolve("claude")


@pytest.mark.parametrize("bad_name", ["", "   ", "-leading", "bad name", "a/b"])
def test_invalid_entry_point_name_raises(
    monkeypatch: pytest.MonkeyPatch, bad_name: str
) -> None:
    group = backends.BACKEND_ENTRY_POINT_GROUP
    eps = [EntryPoint(name=bad_name, value="pkg:Backend", group=group)]
    monkeypatch.setattr(
        backends.importlib.metadata, "entry_points", lambda *, group: eps
    )

    with pytest.raises(ValueError, match="invalid harness backend entry point name"):
        backends.backend_names()


def test_malformed_entry_point_plugin_rejected_before_returning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BrokenEntryPoint:
        name = "broken-plugin"
        value = "broken_pkg:Incomplete"

        def load(self) -> Any:
            class _Incomplete:
                name = "broken-plugin"
                default_model = "m1"
                # missing create() and can_drive()

            return _Incomplete

    monkeypatch.setattr(
        backends.importlib.metadata,
        "entry_points",
        lambda *, group: [_BrokenEntryPoint()],
    )

    with pytest.raises(TypeError, match="does not implement HarnessBackend"):
        backends.resolve("broken-plugin")
