"""Unit tests for dotenv variant template detection in scan_walk."""

from __future__ import annotations

import time
from pathlib import Path

from fi.alk.harness import scan_walk


def _run_walk(root: Path) -> scan_walk._Walk:
    walk = scan_walk._Walk(
        root,
        deadline=time.monotonic() + 30.0,
        clock=time.monotonic,
    )
    walk.run()
    return walk


def _run_description(
    root: Path, entry: str = "agent.py", subfolder: str = ""
) -> scan_walk._Description:
    desc = scan_walk._Description(
        str(root),
        entry,
        subfolder,
        deadline=time.monotonic() + 30.0,
        clock=time.monotonic,
    )
    desc.run()
    return desc


def test_walk_detects_env_dev_and_variant_template_key_names(tmp_path: Path) -> None:
    (tmp_path / "agent.py").write_text("import openai\n", encoding="utf-8")
    (tmp_path / ".env.dev").write_text(
        "ANTHROPIC_API_KEY=\nOPENAI_API_KEY=\n",
        encoding="utf-8",
    )
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / ".env.staging").write_text("DEEPGRAM_API_KEY=\n", encoding="utf-8")
    (sub / ".env.production").write_text("TAVILY_API_KEY=\n", encoding="utf-8")

    walk = _run_walk(tmp_path)
    assert walk.templates[""] == {"ANTHROPIC_API_KEY", "OPENAI_API_KEY"}
    assert walk.template_files[""] == ".env.dev"
    assert walk.templates["sub"] == {"DEEPGRAM_API_KEY", "TAVILY_API_KEY"}
    assert walk.template_files["sub"] == "sub/.env.staging"

    desc = _run_description(tmp_path)
    assert desc.templates["ANTHROPIC_API_KEY"] == ".env.dev"
    assert desc.templates["OPENAI_API_KEY"] == ".env.dev"


def test_walk_extracts_key_names_only_and_never_leaks_dotenv_values(
    tmp_path: Path,
) -> None:
    sentinel_a = "sk-ant-sentinel-never-leak-99999"
    sentinel_b = "super-secret-token-value-xyz789"
    (tmp_path / "agent.py").write_text("import anthropic\n", encoding="utf-8")
    (tmp_path / ".env.dev").write_text(
        f"ANTHROPIC_API_KEY={sentinel_a}\nCUSTOM_TOKEN={sentinel_b}\n",
        encoding="utf-8",
    )

    walk = _run_walk(tmp_path)
    desc = _run_description(tmp_path)

    assert walk.templates[""] == {"ANTHROPIC_API_KEY", "CUSTOM_TOKEN"}
    assert desc.templates == {
        "ANTHROPIC_API_KEY": ".env.dev",
        "CUSTOM_TOKEN": ".env.dev",
    }
    serialized = repr((walk.templates, walk.template_files, desc.templates))
    assert sentinel_a not in serialized
    assert sentinel_b not in serialized


def test_walk_prefers_env_example_over_env_dev_when_both_present(
    tmp_path: Path,
) -> None:
    (tmp_path / "agent.py").write_text("import openai\n", encoding="utf-8")
    (tmp_path / ".env.dev").write_text("DEV_ONLY_KEY=\nSHARED_KEY=\n", encoding="utf-8")
    (tmp_path / ".env.example").write_text(
        "EXAMPLE_ONLY_KEY=\nSHARED_KEY=\n", encoding="utf-8"
    )

    walk = _run_walk(tmp_path)
    assert walk.templates[""] == {"DEV_ONLY_KEY", "EXAMPLE_ONLY_KEY", "SHARED_KEY"}
    assert walk.template_files[""] == ".env.example"

    desc = _run_description(tmp_path)
    assert desc.templates["SHARED_KEY"] == ".env.example"
    assert desc.templates["EXAMPLE_ONLY_KEY"] == ".env.example"
    assert desc.templates["DEV_ONLY_KEY"] == ".env.dev"


def test_walk_excludes_bare_dotenv_and_envrc(tmp_path: Path) -> None:
    (tmp_path / "agent.py").write_text("import openai\n", encoding="utf-8")
    (tmp_path / ".env").write_text("LEAKED_SECRET_KEY=supersecret\n", encoding="utf-8")
    (tmp_path / ".env.local").write_text(
        "LOCAL_SECRET_KEY=local_secret\n", encoding="utf-8"
    )
    (tmp_path / ".envrc").write_text("export DIRENV_KEY=secret\n", encoding="utf-8")

    walk = _run_walk(tmp_path)
    desc = _run_description(tmp_path)

    assert "" not in walk.templates
    assert "" not in walk.template_files
    assert desc.templates == {}
