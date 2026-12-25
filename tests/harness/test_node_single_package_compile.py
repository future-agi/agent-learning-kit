"""Unit tests for single-package TypeScript compile planning in bundle_author_v2."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fi.alk.harness.bundle_author_v2 import (
    _NODE_WORKSPACE_BIN,
    BundleAuthorError,
    _plan_node_process,
)


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _plan(tmp_path: Path, command: list[str]):
    return _plan_node_process(
        tmp_path,
        name="agent",
        root=tmp_path,
        run_override=command,
        control=True,
        needs_secrets=False,
        port=8000,
    )


@pytest.mark.parametrize(
    ("lockfile", "manager"),
    [
        ("package-lock.json", "npm"),
        ("pnpm-lock.yaml", "pnpm"),
        ("yarn.lock", "yarn"),
    ],
)
def test_single_package_ts_adds_admitted_tsc_step_when_dist_missing(
    tmp_path: Path, lockfile: str, manager: str
) -> None:
    (tmp_path / lockfile).write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    _write_json(
        tmp_path / "package.json",
        {
            "name": "ts-agent",
            "version": "1.0.0",
            "scripts": {"build": "tsc", "start": "node dist/index.js"},
            "devDependencies": {"typescript": "^5.6.0"},
        },
    )
    _write_json(
        tmp_path / "tsconfig.json",
        {
            "compilerOptions": {
                "target": "ES2022",
                "module": "NodeNext",
                "outDir": "dist",
                "rootDir": "src",
            }
        },
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "index.ts").write_text(
        "export const ok = true;\n", encoding="utf-8"
    )

    process = _plan(tmp_path, ["node", "dist/index.js"])

    assert "--ignore-scripts" in process.build_commands[1]
    assert process.build_commands[2] == [*_NODE_WORKSPACE_BIN, ".", "tsc"]
    assert process.build_commands[3][-1] == "dist/index.js"
    assert "tsconfig.json" in process.workspace_required_files


def test_single_package_ts_via_npm_start_with_custom_tsconfig(tmp_path: Path) -> None:
    (tmp_path / "package-lock.json").write_text("{}\n", encoding="utf-8")
    _write_json(
        tmp_path / "package.json",
        {
            "name": "ts-agent",
            "version": "1.0.0",
            "scripts": {
                "build": "tsc -p tsconfig.build.json",
                "start": "node dist/server.js",
            },
            "devDependencies": {"typescript": "^5.6.0"},
        },
    )
    _write_json(
        tmp_path / "tsconfig.build.json",
        {"compilerOptions": {"outDir": "dist", "rootDir": "src"}},
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "server.ts").write_text(
        "export const ok = true;\n", encoding="utf-8"
    )

    process = _plan(tmp_path, ["npm", "start"])

    assert "--ignore-scripts" in process.build_commands[1]
    assert process.build_commands[2] == [
        *_NODE_WORKSPACE_BIN,
        ".",
        "tsc",
        "-p",
        "tsconfig.build.json",
    ]
    assert process.build_commands[3][-1] == "dist/server.js"
    assert "tsconfig.build.json" in process.workspace_required_files


def test_single_package_skips_compile_when_dist_already_exists(tmp_path: Path) -> None:
    (tmp_path / "package-lock.json").write_text("{}\n", encoding="utf-8")
    _write_json(
        tmp_path / "package.json",
        {
            "name": "prebuilt-agent",
            "version": "1.0.0",
            "scripts": {"build": "tsc", "start": "node dist/index.js"},
        },
    )
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "index.js").write_text(
        "console.log('ready');\n", encoding="utf-8"
    )

    process = _plan(tmp_path, ["node", "dist/index.js"])

    assert len(process.build_commands) == 2
    assert process.workspace_required_files == ()


def test_single_package_without_build_script_does_not_fail_at_plan_time(
    tmp_path: Path,
) -> None:
    (tmp_path / "package-lock.json").write_text("{}\n", encoding="utf-8")
    _write_json(
        tmp_path / "package.json",
        {
            "name": "plain-agent",
            "version": "1.0.0",
            "scripts": {"start": "node dist/index.js"},
        },
    )

    process = _plan(tmp_path, ["node", "dist/index.js"])

    assert len(process.build_commands) == 2


@pytest.mark.parametrize(
    "bad_build",
    [
        "echo pwned && tsc",
        "esbuild src/index.ts --bundle --outfile=dist/index.js",
    ],
)
def test_single_package_refuses_unsafe_or_unsupported_build_script(
    tmp_path: Path, bad_build: str
) -> None:
    (tmp_path / "package-lock.json").write_text("{}\n", encoding="utf-8")
    _write_json(
        tmp_path / "package.json",
        {
            "name": "unsafe-agent",
            "version": "1.0.0",
            "scripts": {"build": bad_build, "start": "node dist/index.js"},
        },
    )

    with pytest.raises(BundleAuthorError, match="runtime_node_workspace_unbuilt"):
        _plan(tmp_path, ["node", "dist/index.js"])


def test_workspace_package_with_editor_tsconfig_plugins_still_plans_tsc(
    tmp_path: Path,
) -> None:
    (tmp_path / "package-lock.json").write_text("{}\n", encoding="utf-8")
    _write_json(
        tmp_path / "package.json",
        {
            "name": "mono-root",
            "private": True,
            "workspaces": ["packages/*"],
            "devDependencies": {"typescript": "^5.6.0"},
        },
    )
    _write_json(
        tmp_path / "tsconfig.base.json",
        {
            "compilerOptions": {
                "plugins": [{"name": "@effect/language-service"}],
            }
        },
    )
    shared = tmp_path / "packages" / "shared"
    (shared / "src").mkdir(parents=True)
    _write_json(
        shared / "package.json",
        {
            "name": "@mono/shared",
            "version": "1.0.0",
            "main": "dist/index.js",
            "scripts": {"build": "tsc"},
        },
    )
    _write_json(
        shared / "tsconfig.json",
        {
            "extends": "../../tsconfig.base.json",
            "compilerOptions": {"outDir": "dist", "rootDir": "src"},
        },
    )
    (shared / "src" / "index.ts").write_text("export const ok = true;\n", encoding="utf-8")

    member = tmp_path / "packages" / "agent"
    member.mkdir(parents=True)
    _write_json(
        member / "package.json",
        {
            "name": "@mono/agent",
            "version": "1.0.0",
            "dependencies": {"@mono/shared": "*"},
            "scripts": {"start": "node index.js"},
        },
    )
    (member / "index.js").write_text("console.log('ok');\n", encoding="utf-8")

    process = _plan_node_process(
        tmp_path,
        name="agent",
        root=member,
        control=True,
        needs_secrets=False,
        run_override=["node", "index.js"],
    )

    assert any(
        "packages/shared" in cmd and cmd[-1] == "tsc"
        for cmd in process.build_commands
    )
    assert "tsconfig.base.json" in process.workspace_required_files


@pytest.mark.parametrize(
    "build_script",
    [
        "tsc && cp src/prompt.txt dist/prompt.txt",
        "rm -rf dist && tsc",
    ],
)
def test_single_package_with_prestart_hook_keeps_dev_behaviour(
    tmp_path: Path, build_script: str
) -> None:
    (tmp_path / "package-lock.json").write_text("{}\n", encoding="utf-8")
    _write_json(
        tmp_path / "package.json",
        {
            "name": "prestart-agent",
            "version": "1.0.0",
            "scripts": {
                "build": build_script,
                "prestart": "npm run build",
                "start": "node dist/index.js",
            },
            "devDependencies": {"typescript": "^5.6.0"},
        },
    )

    process = _plan(tmp_path, ["npm", "start"])

    # No added compile step and no refusal when prestart handles the build.
    assert len(process.build_commands) == 2
    assert process.workspace_required_files == ()


def test_single_package_node_dot_resolves_package_main_for_dist_probe(
    tmp_path: Path,
) -> None:
    (tmp_path / "package-lock.json").write_text("{}\n", encoding="utf-8")
    _write_json(
        tmp_path / "package.json",
        {
            "name": "dot-main-agent",
            "version": "1.0.0",
            "main": "dist/index.js",
            "scripts": {"build": "tsc", "start": "node ."},
            "devDependencies": {"typescript": "^5.6.0"},
        },
    )
    _write_json(
        tmp_path / "tsconfig.json",
        {"compilerOptions": {"outDir": "dist", "rootDir": "src"}},
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "index.ts").write_text(
        "export const ok = true;\n", encoding="utf-8"
    )

    process = _plan(tmp_path, ["node", "."])

    assert process.build_commands[2] == [*_NODE_WORKSPACE_BIN, ".", "tsc"]
    assert process.build_commands[3][-1] == "dist/index.js"
    assert "tsconfig.json" in process.workspace_required_files


def test_single_package_node_dot_falls_back_to_index_js_when_main_missing(
    tmp_path: Path,
) -> None:
    (tmp_path / "package-lock.json").write_text("{}\n", encoding="utf-8")
    _write_json(
        tmp_path / "package.json",
        {
            "name": "dot-index-fallback-agent",
            "version": "1.0.0",
            "main": "dist/index.js",
            "scripts": {"build": "tsc", "start": "node ."},
            "devDependencies": {"typescript": "^5.6.0"},
        },
    )
    _write_json(
        tmp_path / "tsconfig.json",
        {"compilerOptions": {"outDir": "dist", "rootDir": "src"}},
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "index.ts").write_text(
        "export const ok = true;\n", encoding="utf-8"
    )
    (tmp_path / "index.js").write_text("console.log('ready');\n", encoding="utf-8")

    process = _plan(tmp_path, ["node", "."])

    # Node falls back to index.js when package.json main is absent, so `node .`
    # already resolves and must not be flagged missing or force a tsc build.
    assert len(process.build_commands) == 2
    assert process.workspace_required_files == ()


@pytest.mark.parametrize(
    ("start_script", "build_script"),
    [
        ("node node_modules/tsx/dist/cli.mjs src/index.ts", "esbuild src/index.ts"),
        ("node ./node_modules/.bin/tsx src/index.ts", "tsc"),
    ],
)
def test_single_package_node_modules_entrypoint_keeps_dev_behaviour(
    tmp_path: Path, start_script: str, build_script: str
) -> None:
    (tmp_path / "package-lock.json").write_text("{}\n", encoding="utf-8")
    _write_json(
        tmp_path / "package.json",
        {
            "name": "node-modules-runner-agent",
            "version": "1.0.0",
            "scripts": {
                "build": build_script,
                "start": start_script,
            },
            "devDependencies": {"typescript": "^5.6.0", "tsx": "^4.0.0"},
        },
    )
    _write_json(
        tmp_path / "tsconfig.json",
        {"compilerOptions": {"outDir": "dist", "rootDir": "src"}},
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "index.ts").write_text(
        "export const ok = true;\n", encoding="utf-8"
    )

    process = _plan(tmp_path, ["npm", "start"])

    # node_modules paths are populated during dependency install, not workspace build:
    # never refuse with runtime_node_workspace_unbuilt or force an extra tsc compile.
    assert len(process.build_commands) == 2
    assert process.workspace_required_files == ()
