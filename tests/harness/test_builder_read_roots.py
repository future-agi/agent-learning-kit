from __future__ import annotations

import asyncio
from pathlib import Path

from fi.alk.harness.backends.files import file_tools
from fi.alk.harness.builder import open_for_building
from fi.alk.harness.chat_policy import apply_chat_policy, load_chat_policy
from fi.alk.harness.config import gate_hooks
from fi.alk.harness.sources import RepoSource


def _decision(hook_result: dict) -> str:
    return (hook_result.get("hookSpecificOutput") or {}).get("permissionDecision", "")


def _make_workspace(tmp_path: Path) -> tuple[Path, Path, Path]:
    source_dir = tmp_path / "agent_source"
    source_dir.mkdir()
    (source_dir / "agent.py").write_text("def run(): return 'ok'\n", encoding="utf-8")

    out_dir = tmp_path / "builder_out"
    out_dir.mkdir()
    (out_dir / "notes.md").write_text("draft notes\n", encoding="utf-8")

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "other.txt").write_text("outside content\n", encoding="utf-8")
    return source_dir, out_dir, outside_dir


def test_open_for_building_without_contract_confines_reads_to_source_and_output(
    tmp_path,
):
    source_dir, out_dir, outside_dir = _make_workspace(tmp_path)
    stage = open_for_building(None, out=out_dir, source=RepoSource("demo", source_dir))
    spec = stage.spec

    assert spec.cwd == str(out_dir)
    assert spec.read_root == (str(source_dir), str(out_dir))
    assert "Write" not in spec.builtins
    assert "Edit" not in spec.builtins
    assert "Bash" not in spec.builtins

    own = [name for name in spec.granted() if name != "Agent"]
    per_worker = {
        name: [tool for tool in worker.granted(spec) if tool != "Agent"]
        for name, worker in spec.workers.items()
    }
    worker_roots = {name: worker.read_root for name, worker in spec.workers.items()}
    hooks = gate_hooks(own, per_worker, spec.read_root, worker_roots)
    refuse = hooks["PreToolUse"][0].hooks[0]

    async def check(
        tool: str, tool_input: dict, *, agent_id: str = "", agent_type: str = ""
    ) -> dict:
        payload = {"tool_name": tool, "tool_input": tool_input, "cwd": str(out_dir)}
        if agent_id:
            payload["agent_id"] = agent_id
            payload["agent_type"] = agent_type
        return await refuse(payload, "tu_1", None)

    async def scenario() -> None:
        # Reads and searches inside source_dir are allowed.
        assert (
            _decision(await check("Read", {"file_path": str(source_dir / "agent.py")}))
            == ""
        )
        assert (
            _decision(await check("Glob", {"pattern": "*.py", "path": str(source_dir)}))
            == ""
        )
        assert (
            _decision(
                await check("Grep", {"pattern": "def run", "path": str(source_dir)})
            )
            == ""
        )

        # Reads and searches inside out_dir (relative and absolute) are allowed.
        assert _decision(await check("Read", {"file_path": "notes.md"})) == ""
        assert (
            _decision(await check("Read", {"file_path": str(out_dir / "notes.md")}))
            == ""
        )
        assert _decision(await check("Glob", {"pattern": "*.md"})) == ""
        assert _decision(await check("Grep", {"pattern": "draft"})) == ""

        # Reads and searches outside both roots are refused.
        assert (
            _decision(
                await check("Read", {"file_path": str(outside_dir / "other.txt")})
            )
            == "deny"
        )
        assert (
            _decision(await check("Read", {"file_path": "../outside/other.txt"}))
            == "deny"
        )
        assert (
            _decision(
                await check("Glob", {"pattern": "*.txt", "path": str(outside_dir)})
            )
            == "deny"
        )
        assert (
            _decision(
                await check("Grep", {"pattern": "outside", "path": str(outside_dir)})
            )
            == "deny"
        )

        # Built-in write tools are refused; writes happen only through output-scoped servers.
        assert (
            _decision(
                await check(
                    "Write", {"file_path": str(source_dir / "new.py"), "content": "x"}
                )
            )
            == "deny"
        )
        assert (
            _decision(await check("Edit", {"file_path": str(source_dir / "agent.py")}))
            == "deny"
        )

        # Symlink inside either root pointing outside both is refused for Read and search.
        escape_link = out_dir / "escape.txt"
        escape_link.symlink_to(outside_dir / "other.txt")
        assert _decision(await check("Read", {"file_path": str(escape_link)})) == "deny"
        assert (
            _decision(await check("Grep", {"pattern": "outside", "path": str(out_dir)}))
            == "deny"
        )
        escape_link.unlink()

        # The reader sub-agent remains confined strictly to source_dir (not out_dir or outside_dir).
        assert (
            _decision(
                await check(
                    "Read",
                    {"file_path": str(source_dir / "agent.py")},
                    agent_id="w1",
                    agent_type="agent_reader",
                )
            )
            == ""
        )
        assert (
            _decision(
                await check(
                    "Read",
                    {"file_path": str(out_dir / "notes.md")},
                    agent_id="w1",
                    agent_type="agent_reader",
                )
            )
            == "deny"
        )
        assert (
            _decision(
                await check(
                    "Read",
                    {"file_path": str(outside_dir / "other.txt")},
                    agent_id="w1",
                    agent_type="agent_reader",
                )
            )
            == "deny"
        )

    asyncio.run(scenario())


def test_file_tools_two_root_allowlist_for_read_glob_grep(tmp_path):
    source_dir, out_dir, outside_dir = _make_workspace(tmp_path)
    tools = {
        spec.name: spec.handler
        for spec in file_tools(str(out_dir), read_root=(str(source_dir), str(out_dir)))
    }

    async def scenario() -> None:
        ok_src = await tools["Read"]({"file_path": str(source_dir / "agent.py")})
        assert not ok_src.get("is_error")
        assert "def run" in ok_src["content"][0]["text"]

        ok_out = await tools["Read"]({"file_path": "notes.md"})
        assert not ok_out.get("is_error")
        assert "draft notes" in ok_out["content"][0]["text"]

        bad_read = await tools["Read"]({"file_path": str(outside_dir / "other.txt")})
        assert bad_read.get("is_error") is True

        ok_glob_src = await tools["Glob"]({"pattern": "*.py", "path": str(source_dir)})
        assert not ok_glob_src.get("is_error")
        assert "agent.py" in ok_glob_src["content"][0]["text"]

        ok_glob_out = await tools["Glob"]({"pattern": "*.md"})
        assert not ok_glob_out.get("is_error")
        assert "notes.md" in ok_glob_out["content"][0]["text"]

        bad_glob = await tools["Glob"]({"pattern": "*.txt", "path": str(outside_dir)})
        assert bad_glob.get("is_error") is True

        ok_grep_src = await tools["Grep"](
            {"pattern": "def run", "path": str(source_dir)}
        )
        assert not ok_grep_src.get("is_error")
        assert "agent.py" in ok_grep_src["content"][0]["text"]

        ok_grep_out = await tools["Grep"]({"pattern": "draft"})
        assert not ok_grep_out.get("is_error")
        assert "notes.md" in ok_grep_out["content"][0]["text"]

        bad_grep = await tools["Grep"]({"pattern": "outside", "path": str(outside_dir)})
        assert bad_grep.get("is_error") is True

    asyncio.run(scenario())


def test_chat_policy_preserves_two_root_read_root(tmp_path):
    source_dir, out_dir, _ = _make_workspace(tmp_path)
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        "schema_version: 1\nharness_chat:\n  enabled: true\n", encoding="utf-8"
    )
    policy = load_chat_policy(policy_path)
    stage = open_for_building(None, out=out_dir, source=RepoSource("demo", source_dir))
    kept = apply_chat_policy(stage.spec, stage="builder", policy=policy)
    assert kept.read_root == (str(source_dir), str(out_dir))
