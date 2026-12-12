"""Tests for install_ladder.SAFE_ARGV, Node prefix preservation, and validate()."""

from __future__ import annotations

import pytest

from fi.alk.harness.bundle_author_v2 import (
    _NPM_INSTALL,
    _NPM_INSTALL_PINNED_UNLOCKED,
    _NPM_INSTALL_UNLOCKED,
    _NPM_INSTALL_UNPINNED,
    _PNPM_INSTALL,
    _YARN1_INSTALL,
    _YARN_BERRY_INSTALL,
    _uv_sync_build_command,
)
from fi.alk.harness.install_ladder import (
    POETRY_EXPORT_OUTPUT,
    POETRY_EXPORT_PLUGIN,
    POETRY_VERSION,
    SAFE_ARGV,
    Tier,
    TierId,
    validate,
)


def _all_valid_tiers() -> list[Tier]:
    return [
        Tier(
            id=TierId.NPM_UNLOCKED,
            reset=("node_modules",),
            commands=(tuple(_NPM_INSTALL_PINNED_UNLOCKED),),
        ),
        Tier(
            id=TierId.NPM_UNLOCKED,
            reset=("node_modules",),
            commands=(tuple(_NPM_INSTALL_UNLOCKED),),
        ),
        Tier(
            id=TierId.NPM_UNLOCKED_LEGACY_PEERS,
            reset=("node_modules",),
            commands=((*_NPM_INSTALL_PINNED_UNLOCKED, "--legacy-peer-deps"),),
        ),
        Tier(
            id=TierId.NPM_UNLOCKED_LEGACY_PEERS,
            reset=("node_modules",),
            commands=((*_NPM_INSTALL_UNLOCKED, "--legacy-peer-deps"),),
        ),
        Tier(
            id=TierId.PNPM_UNFROZEN,
            reset=("node_modules",),
            commands=(
                tuple(
                    "--no-frozen-lockfile" if tok == "--frozen-lockfile" else tok
                    for tok in _PNPM_INSTALL
                ),
            ),
        ),
        Tier(
            id=TierId.YARN1_UNFROZEN,
            reset=("node_modules",),
            commands=(
                tuple(tok for tok in _YARN1_INSTALL if tok != "--frozen-lockfile"),
            ),
        ),
        Tier(
            id=TierId.YARN_BERRY_MUTABLE,
            reset=("node_modules",),
            commands=(
                tuple(tok for tok in _YARN_BERRY_INSTALL if tok != "--immutable"),
            ),
        ),
        Tier(
            id=TierId.UV_PIP_PROJECT,
            reset=(".venv",),
            commands=(
                (
                    "uv",
                    "--no-config",
                    "venv",
                    "--allow-existing",
                    "--python",
                    "python3.12",
                    ".venv",
                ),
                (
                    "uv",
                    "--no-config",
                    "pip",
                    "install",
                    "--no-cache",
                    "--python",
                    ".venv/bin/python",
                    ".",
                ),
            ),
        ),
        Tier(
            id=TierId.UV_PIP_PROJECT,
            reset=(".venv",),
            commands=(
                (
                    "uv",
                    "--no-config",
                    "venv",
                    "--allow-existing",
                    "--python",
                    "python3.13",
                    ".venv",
                ),
                (
                    "uv",
                    "--no-config",
                    "pip",
                    "install",
                    "--no-cache",
                    "--python",
                    ".venv/bin/python",
                    ".[openai,voice-2]",
                ),
            ),
        ),
        Tier(
            id=TierId.POETRY_EXPORT,
            reset=(".venv",),
            commands=(
                (
                    "uv",
                    "--no-config",
                    "venv",
                    "--allow-existing",
                    "--python",
                    "python3.12",
                    ".venv",
                ),
                (
                    "uvx",
                    "--no-config",
                    "--from",
                    POETRY_VERSION,
                    "--with",
                    POETRY_EXPORT_PLUGIN,
                    "poetry",
                    "export",
                    "--only",
                    "main",
                    "--without-hashes",
                    "-f",
                    "requirements.txt",
                    "-o",
                    POETRY_EXPORT_OUTPUT,
                ),
                (
                    "uv",
                    "--no-config",
                    "pip",
                    "install",
                    "--no-cache",
                    "--python",
                    ".venv/bin/python",
                    "-r",
                    POETRY_EXPORT_OUTPUT,
                ),
                (
                    "uv",
                    "--no-config",
                    "pip",
                    "install",
                    "--no-cache",
                    "--no-deps",
                    "--python",
                    ".venv/bin/python",
                    ".",
                ),
            ),
        ),
        Tier(
            id=TierId.PY_NEXT_VERSION,
            reset=(".venv",),
            commands=(
                (
                    "uv",
                    "sync",
                    "--no-cache",
                    "--python",
                    "python3.11",
                    "--no-dev",
                    "--extra",
                    "server",
                ),
            ),
        ),
        Tier(
            id=TierId.PY_NEXT_VERSION,
            reset=(".venv",),
            commands=(
                ("python3.14", "-m", "venv", ".venv"),
                (
                    ".venv/bin/python",
                    "-m",
                    "pip",
                    "install",
                    "--requirement",
                    "requirements.txt",
                ),
            ),
        ),
    ]


@pytest.mark.parametrize("tier", _all_valid_tiers(), ids=lambda t: t.id.value)
def test_every_tier_command_validates(tier: Tier) -> None:
    validate(tier)


def test_every_safe_argv_node_entry_keeps_script_guard() -> None:
    assert SAFE_ARGV
    for cmd in SAFE_ARGV:
        if "yarn" in cmd and "YARN_ENABLE_SCRIPTS=0" in cmd:
            assert "--mode=skip-build" in cmd
        else:
            assert "--ignore-scripts" in cmd


def test_derived_node_argv_preserve_tier0_env_prefix_byte_for_byte() -> None:
    cases = [
        (_NPM_INSTALL, tuple(_NPM_INSTALL_PINNED_UNLOCKED)),
        (_NPM_INSTALL_UNPINNED, tuple(_NPM_INSTALL_UNLOCKED)),
        (_NPM_INSTALL, (*_NPM_INSTALL_PINNED_UNLOCKED, "--legacy-peer-deps")),
        (_NPM_INSTALL_UNPINNED, (*_NPM_INSTALL_UNLOCKED, "--legacy-peer-deps")),
        (
            _PNPM_INSTALL,
            tuple(
                "--no-frozen-lockfile" if tok == "--frozen-lockfile" else tok
                for tok in _PNPM_INSTALL
            ),
        ),
        (
            _YARN1_INSTALL,
            tuple(tok for tok in _YARN1_INSTALL if tok != "--frozen-lockfile"),
        ),
        (
            _YARN_BERRY_INSTALL,
            tuple(tok for tok in _YARN_BERRY_INSTALL if tok != "--immutable"),
        ),
    ]
    for tier0, derived in cases:
        assert derived in SAFE_ARGV
        corepack_idx = tier0.index("corepack")
        assert list(derived[: corepack_idx + 2]) == list(tier0[: corepack_idx + 2])


@pytest.mark.parametrize(
    ("tier_id", "mutated_cmd"),
    [
        # Dropped --ignore-scripts
        (
            TierId.NPM_UNLOCKED,
            tuple(tok for tok in _NPM_INSTALL_UNLOCKED if tok != "--ignore-scripts"),
        ),
        (
            TierId.PNPM_UNFROZEN,
            tuple(
                "--no-frozen-lockfile" if tok == "--frozen-lockfile" else tok
                for tok in _PNPM_INSTALL
                if tok != "--ignore-scripts"
            ),
        ),
        # Dropped --mode=skip-build for Yarn Berry
        (
            TierId.YARN_BERRY_MUTABLE,
            tuple(
                tok
                for tok in _YARN_BERRY_INSTALL
                if tok not in ("--immutable", "--mode=skip-build")
            ),
        ),
        # Added --unsafe-perm
        (
            TierId.NPM_UNLOCKED,
            (*_NPM_INSTALL_UNLOCKED, "--unsafe-perm"),
        ),
        # Semicolon in a token
        (
            TierId.NPM_UNLOCKED,
            (*_NPM_INSTALL_UNLOCKED, "--legacy-peer-deps;id"),
        ),
        (
            TierId.UV_PIP_PROJECT,
            (
                "uv",
                "pip",
                "install",
                "--no-cache",
                "--python",
                ".venv/bin/python",
                ".;whoami",
            ),
        ),
        # Pipe / command substitution in a token
        (
            TierId.PY_NEXT_VERSION,
            (
                "uv",
                "sync",
                "--no-cache",
                "--python",
                "python3.12",
                "--no-dev",
                "--extra",
                "a|b",
            ),
        ),
        # Missing --no-config on ladder uv/uvx commands is refused
        (
            TierId.UV_PIP_PROJECT,
            ("uv", "venv", "--allow-existing", "--python", "python3.12", ".venv"),
        ),
        (
            TierId.UV_PIP_PROJECT,
            ("uv", "pip", "install", "--no-cache", "--python", ".venv/bin/python", "."),
        ),
        (
            TierId.POETRY_EXPORT,
            (
                "uvx",
                "--from",
                POETRY_VERSION,
                "--with",
                POETRY_EXPORT_PLUGIN,
                "poetry",
                "export",
                "--only",
                "main",
                "--without-hashes",
                "-f",
                "requirements.txt",
                "-o",
                POETRY_EXPORT_OUTPUT,
            ),
        ),
        # Node command smuggled under a Python tier id without --ignore-scripts
        (
            TierId.UV_PIP_PROJECT,
            ("env", "COREPACK_ENV_FILE=0", "corepack", "npm", "install"),
        ),
    ],
)
def test_mutated_commands_are_refused(
    tier_id: TierId, mutated_cmd: tuple[str, ...]
) -> None:
    tier = Tier(id=tier_id, reset=(".venv",), commands=(mutated_cmd,))
    with pytest.raises(ValueError):
        validate(tier)


@pytest.mark.parametrize(
    ("tier_id", "bad_cmd"),
    [
        # python3.9 and python3.10 refused
        (
            TierId.UV_PIP_PROJECT,
            ("uv", "venv", "--allow-existing", "--python", "python3.9", ".venv"),
        ),
        (
            TierId.PY_NEXT_VERSION,
            ("uv", "sync", "--no-cache", "--python", "python3.9", "--no-dev"),
        ),
        (
            TierId.PY_NEXT_VERSION,
            ("python3.10", "-m", "venv", ".venv"),
        ),
        # Absolute interpreter path refused
        (
            TierId.UV_PIP_PROJECT,
            (
                "uv",
                "venv",
                "--allow-existing",
                "--python",
                "/usr/bin/python3.12",
                ".venv",
            ),
        ),
        (
            TierId.PY_NEXT_VERSION,
            ("/usr/bin/python3.12", "-m", "venv", ".venv"),
        ),
        # Absolute requirement or target paths refused
        (
            TierId.UV_PIP_PROJECT,
            (
                "uv",
                "pip",
                "install",
                "--no-cache",
                "--python",
                ".venv/bin/python",
                "/tmp/pkg",
            ),
        ),
        (
            TierId.PY_NEXT_VERSION,
            (
                "uv",
                "pip",
                "install",
                "--no-cache",
                "--python",
                ".venv/bin/python",
                "-r",
                "/etc/passwd",
            ),
        ),
        (
            TierId.PY_NEXT_VERSION,
            (
                ".venv/bin/python",
                "-m",
                "pip",
                "install",
                "--requirement",
                "../outside.txt",
            ),
        ),
        # Unpinned poetry / --no-plugins (hides export) refused
        (
            TierId.POETRY_EXPORT,
            (
                "uvx",
                "--from",
                "poetry",
                "--with",
                POETRY_EXPORT_PLUGIN,
                "poetry",
                "export",
                "--only",
                "main",
                "--without-hashes",
                "-f",
                "requirements.txt",
                "-o",
                POETRY_EXPORT_OUTPUT,
            ),
        ),
        (
            TierId.POETRY_EXPORT,
            (
                "uvx",
                "--from",
                POETRY_VERSION,
                "--with",
                POETRY_EXPORT_PLUGIN,
                "poetry",
                "--no-plugins",
                "export",
                "--only",
                "main",
                "--without-hashes",
                "-f",
                "requirements.txt",
                "-o",
                POETRY_EXPORT_OUTPUT,
            ),
        ),
    ],
)
def test_python_templates_refuse_disallowed_versions_and_absolute_paths(
    tier_id: TierId, bad_cmd: tuple[str, ...]
) -> None:
    tier = Tier(id=tier_id, reset=(".venv",), commands=(bad_cmd,))
    with pytest.raises(ValueError):
        validate(tier)


@pytest.mark.parametrize(
    "bad_reset",
    [(".",), ("../.venv",), ("/tmp/venv",), ("src",)],
)
def test_validate_refuses_unlisted_reset_dirs(bad_reset: tuple[str, ...]) -> None:
    tier = Tier(
        id=TierId.NPM_UNLOCKED,
        reset=bad_reset,
        commands=(tuple(_NPM_INSTALL_UNLOCKED),),
    )
    with pytest.raises(ValueError, match="install_ladder_reset_invalid"):
        validate(tier)


def test_validate_accepts_exact_uv_sync_retry_wrappers_and_refuses_tampering(
    tmp_path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\n[build-system]\nrequires = ["hatchling"]\n',
        encoding="utf-8",
    )
    unlocked_wrapper = tuple(
        _uv_sync_build_command(
            tmp_path, "python3.13", extra_arguments=["--extra", "api"]
        )
    )
    validate(
        Tier(id=TierId.PY_NEXT_VERSION, reset=(".venv",), commands=(unlocked_wrapper,))
    )

    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    locked_wrapper = tuple(
        _uv_sync_build_command(
            tmp_path, "python3.11", extra_arguments=["--extra", "api"]
        )
    )
    validate(
        Tier(id=TierId.PY_NEXT_VERSION, reset=(".venv",), commands=(locked_wrapper,))
    )

    # Mutating a single character in the shell script must be refused!
    tampered_locked = (
        locked_wrapper[0],
        locked_wrapper[1],
        locked_wrapper[2] + "\nid",
    )
    with pytest.raises(ValueError):
        validate(
            Tier(
                id=TierId.PY_NEXT_VERSION,
                reset=(".venv",),
                commands=(tampered_locked,),
            )
        )
    # Disallowed Python 3.9 inside a valid-looking wrapper must be refused!
    bad_py_wrapper = tuple(_uv_sync_build_command(tmp_path, "python3.9"))
    with pytest.raises(ValueError):
        validate(
            Tier(
                id=TierId.PY_NEXT_VERSION,
                reset=(".venv",),
                commands=(bad_py_wrapper,),
            )
        )
