from __future__ import annotations

import asyncio
from pathlib import Path

from fi.alk.harness.backends.files import file_tools, source_refusal


def _make_tree(tmp_path: Path) -> tuple[Path, Path]:
    source = tmp_path / "source"
    (source / "sub").mkdir(parents=True)
    (source / "agent.py").write_text("def run(): return 'inside'\n", encoding="utf-8")
    (source / "sub" / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "other.py").write_text("VALUE = 2\n", encoding="utf-8")
    return source, outside


def _tools(source: Path) -> dict:
    return {
        spec.name: spec.handler for spec in file_tools(str(source), read_root=str(source))
    }


def test_file_tools_refuse_parent_directory_segments_even_when_resolving_inside(
    tmp_path: Path,
) -> None:
    source, _ = _make_tree(tmp_path)
    tools = _tools(source)

    async def scenario() -> None:
        for tool_name, args in (
            ("Read", {"file_path": "sub/../agent.py"}),
            ("Glob", {"pattern": "*.py", "path": "sub/.."}),
            ("Grep", {"pattern": "VALUE", "path": "sub/.."}),
        ):
            result = await tools[tool_name](args)
            assert result.get("is_error") is True
            assert result["content"][0]["text"] == source_refusal(
                tool_name, args, str(source), str(source)
            )

    asyncio.run(scenario())


def test_file_tools_glob_refuses_climbing_escaped_and_range_patterns(
    tmp_path: Path,
) -> None:
    source, _ = _make_tree(tmp_path)
    tools = _tools(source)

    async def scenario() -> None:
        for pattern in (
            "../outside/*.py",
            "{agent.py,../outside/other.py}",
            r"\../*.py",
            "{a..z}/*.py",
            "{" + ",".join(f"f{i}" for i in range(65)) + "}.py",
        ):
            args = {"pattern": pattern}
            result = await tools["Glob"](args)
            assert result.get("is_error") is True
            assert result["content"][0]["text"] == source_refusal(
                "Glob", args, str(source), str(source)
            )

    asyncio.run(scenario())


def test_file_tools_refuse_direct_and_chained_symlinks_leaving_source_root(
    tmp_path: Path,
) -> None:
    source, outside = _make_tree(tmp_path)
    tools = _tools(source)

    direct = source / "direct_escape.py"
    direct.symlink_to(outside / "other.py")

    async def check_direct() -> None:
        read_res = await tools["Read"]({"file_path": "direct_escape.py"})
        assert read_res.get("is_error") is True
        glob_res = await tools["Glob"]({"pattern": "*.py"})
        assert glob_res.get("is_error") is True
        grep_res = await tools["Grep"]({"pattern": "VALUE"})
        assert grep_res.get("is_error") is True

    asyncio.run(check_direct())
    direct.unlink()

    # Chain through an in-source directory symlink into a subfolder holding an escaping link.
    (source / "sub" / "nested_escape.py").symlink_to(outside / "other.py")
    (source / "chain_dir").symlink_to(source / "sub", target_is_directory=True)

    async def check_chained() -> None:
        glob_res = await tools["Glob"]({"pattern": "*.py", "path": "chain_dir"})
        assert glob_res.get("is_error") is True
        grep_res = await tools["Grep"]({"pattern": "VALUE", "path": "chain_dir"})
        assert grep_res.get("is_error") is True

    asyncio.run(check_chained())


def test_file_tools_allow_in_source_reads_searches_and_internal_symlinks(
    tmp_path: Path,
) -> None:
    source, _ = _make_tree(tmp_path)
    (source / "internal_link.py").symlink_to(source / "sub" / "helper.py")
    tools = _tools(source)

    async def scenario() -> None:
        read_res = await tools["Read"]({"file_path": "internal_link.py"})
        assert not read_res.get("is_error")
        assert "VALUE = 1" in read_res["content"][0]["text"]

        glob_res = await tools["Glob"]({"pattern": "*.py"})
        assert not glob_res.get("is_error")
        assert "agent.py" in glob_res["content"][0]["text"]

        grep_res = await tools["Grep"]({"pattern": "VALUE"})
        assert not grep_res.get("is_error")
        assert "helper.py" in grep_res["content"][0]["text"]

    asyncio.run(scenario())
