"""user_files: where the harness expects a file of its own, it never opens a link or a FIFO, and it
gives a folder away without entering a link."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import user_files


def _within(seconds: float, call):
    """``call``'s result or exception, failing the test if it is still blocked after ``seconds``."""
    outcome: dict[str, Any] = {}

    def target() -> None:
        try:
            outcome["value"] = call()
        except BaseException as exc:  # noqa: BLE001 - handed back to the test
            outcome["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "blocked opening a FIFO"
    return outcome


# --- writing a log -------------------------------------------------------------------------------


def test_a_fifo_where_a_log_goes_is_replaced_not_waited_on(tmp_path):
    log = tmp_path / "process.log"
    os.mkfifo(log)

    outcome = _within(5, lambda: user_files.open_log(log))

    with outcome["value"] as handle:
        handle.write(b"from the agent")
    assert log.is_file() and log.read_bytes() == b"from the agent"


def test_a_log_of_its_own_is_emptied_in_place(tmp_path):
    log = tmp_path / "process.log"
    log.write_text("the last run\n")
    inode = log.stat().st_ino

    with user_files.open_log(log) as handle:
        handle.write(b"this run\n")

    assert log.read_text() == "this run\n" and log.stat().st_ino == inode


def test_a_log_handed_to_a_child_blocks_like_any_file(tmp_path):
    with user_files.open_log(tmp_path / "process.log") as handle:
        assert os.get_blocking(handle.fileno())


# --- reading one back ----------------------------------------------------------------------------


def test_a_fifo_read_back_fails_like_a_missing_file(tmp_path):
    log = tmp_path / "process.log"
    os.mkfifo(log)

    outcome = _within(5, lambda: user_files.read_text(log))

    assert isinstance(outcome.get("error"), OSError)


@pytest.mark.parametrize("link", [os.symlink, os.link], ids=["symlink", "hard link"])
def test_a_link_read_back_fails_like_a_missing_file(tmp_path, link):
    case = tmp_path / "case.yaml"
    case.write_text("held-back case\n")
    log = tmp_path / "process.log"
    link(case, log)

    with pytest.raises(OSError):
        user_files.read_text(log)


def test_a_file_of_its_own_reads_back_whole(tmp_path):
    log = tmp_path / "process.log"
    log.write_bytes(b"line one\nnot utf-8: \xff\n")

    assert user_files.read_text(log) == "line one\nnot utf-8: �\n"


# --- giving a folder away ------------------------------------------------------------------------


def _recorder(chown_path, calls: list[Path]):
    def chown(path, uid, gid, dir_fd=None):
        calls.append(chown_path(path, dir_fd))

    return chown


def test_a_file_with_another_name_is_never_given_away(tmp_path, chown_path):
    tree = tmp_path / "world"
    tree.mkdir()
    (tree / "own.txt").write_text("")
    harness_file = tmp_path / "harness.txt"
    harness_file.write_text("")
    os.link(harness_file, tree / "linked.txt")
    calls: list[Path] = []

    user_files.own_tree(tree, uid=1, gid=1, chown=_recorder(chown_path, calls))

    assert sorted(calls) == [tree, tree / "own.txt"]


def test_an_entry_removed_while_the_walk_runs_is_passed_over(tmp_path, chown_path):
    tree = tmp_path / "world"
    tree.mkdir()
    for name in ("a", "b"):
        (tree / name).write_text("")
    calls: list[Path] = []

    def chown(path, uid, gid, dir_fd=None):
        target = chown_path(path, dir_fd)
        calls.append(target)
        if target.name in ("a", "b"):
            # The process removes its other file between the walk's listing and its turn.
            (tree / ({"a": "b", "b": "a"}[target.name])).unlink(missing_ok=True)

    user_files.own_tree(tree, uid=1, gid=1, chown=chown)

    assert len(calls) == 2  # the folder and the one file still there


def test_a_folder_given_away_must_not_itself_be_a_link(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "world").symlink_to(real, target_is_directory=True)

    with pytest.raises(OSError):
        user_files.own_tree(tmp_path / "world", uid=1, gid=1, chown=lambda *a, **k: None)


# --- below a folder the harness trusts --------------------------------------------------------


def _receipt_under_a_linked_folder(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A lifecycle folder whose ``receipts`` a user swapped for a link to the harness's files."""
    harness = tmp_path / "harness" / "deep"
    harness.mkdir(parents=True)
    (harness / "receipt.json").write_text("held back\n", encoding="utf-8")
    lifecycle = tmp_path / "provider" / "w0"
    lifecycle.mkdir(parents=True)
    (lifecycle / "receipts").symlink_to(tmp_path / "harness", target_is_directory=True)
    return lifecycle, lifecycle / "receipts" / "deep" / "receipt.json", harness


def test_a_read_below_a_folder_never_passes_a_linked_folder(tmp_path):
    lifecycle, receipt, _ = _receipt_under_a_linked_folder(tmp_path)

    with pytest.raises(OSError):
        user_files.read_text(receipt, beneath=lifecycle)


def test_a_read_below_a_folder_reads_its_own_nested_file(tmp_path):
    lifecycle = tmp_path / "w0"
    (lifecycle / "receipts" / "deep").mkdir(parents=True)
    (lifecycle / "receipts" / "deep" / "receipt.json").write_text("{}", encoding="utf-8")

    text = user_files.read_text(lifecycle / "receipts" / "deep" / "receipt.json", beneath=lifecycle)

    assert text == "{}"


def test_a_read_outside_its_folder_is_refused(tmp_path):
    (tmp_path / "w0").mkdir()
    (tmp_path / "other.json").write_text("{}", encoding="utf-8")

    with pytest.raises(OSError):
        user_files.read_text(tmp_path / "w0" / ".." / "other.json", beneath=tmp_path / "w0")
    with pytest.raises(OSError):
        user_files.read_text(tmp_path / "other.json", beneath=tmp_path / "w0")


def test_a_read_longer_than_its_limit_is_refused(tmp_path):
    receipt = tmp_path / "receipt.json"
    receipt.write_bytes(b"x" * 65)

    assert user_files.read_text(receipt, limit=65) == "x" * 65
    with pytest.raises(OSError, match="longer than 64 bytes"):
        user_files.read_text(receipt, limit=64)


def test_folders_are_never_made_through_a_linked_folder(tmp_path):
    lifecycle, receipt, harness = _receipt_under_a_linked_folder(tmp_path)

    with pytest.raises(OSError):
        user_files.make_folders(receipt.parent / "deeper", beneath=lifecycle)

    assert sorted(path.name for path in harness.iterdir()) == ["receipt.json"]


def test_folders_below_a_folder_are_made_at_any_depth(tmp_path):
    lifecycle = tmp_path / "w0"
    lifecycle.mkdir()

    user_files.make_folders(lifecycle / "receipts" / "deep", beneath=lifecycle)
    user_files.make_folders(lifecycle / "receipts" / "deep", beneath=lifecycle)  # already there

    assert (lifecycle / "receipts" / "deep").is_dir()


def test_mark_file_and_read_appended_text_scopes_to_newly_written_bytes(tmp_path):
    log = tmp_path / "process.log"
    log.write_text("earlier call error\n", encoding="utf-8")

    mark = user_files.mark_file(log, beneath=tmp_path)
    assert mark.file_id is not None
    assert mark.size == len(b"earlier call error\n")
    assert user_files.read_appended_text(log, mark, max_bytes=1024, beneath=tmp_path) == ""

    with log.open("a", encoding="utf-8") as handle:
        handle.write("current call error\n")

    assert (
        user_files.read_appended_text(log, mark, max_bytes=1024, beneath=tmp_path)
        == "current call error\n"
    )


def test_mark_file_missing_then_created_reads_all_new_bytes(tmp_path):
    log = tmp_path / "worlds" / "w0" / "agent" / "process.log"
    mark = user_files.mark_file(log, beneath=tmp_path)
    assert mark.file_id is None
    assert mark.size == 0

    log.parent.mkdir(parents=True)
    log.write_text("created during call\n", encoding="utf-8")

    assert (
        user_files.read_appended_text(log, mark, max_bytes=1024, beneath=tmp_path)
        == "created during call\n"
    )


def test_read_appended_text_handles_rotation_truncation_and_in_place_rewrite(tmp_path):
    log = tmp_path / "process.log"
    log.write_text("A" * 80 + "\n", encoding="utf-8")
    mark = user_files.mark_file(log)

    # Truncated and overwritten past the original offset on the same inode.
    with log.open("r+b") as handle:
        handle.truncate(0)
        handle.write(b"B" * 120 + b"\n")

    assert user_files.read_appended_text(log, mark, max_bytes=1024) == "B" * 120 + "\n"

    # Replaced with a brand-new inode.
    replacement = tmp_path / "process.log.new"
    replacement.write_text("replaced file\n", encoding="utf-8")
    replacement.replace(log)
    assert user_files.read_appended_text(log, mark, max_bytes=1024) == "replaced file\n"


def test_read_appended_text_bounds_large_deltas_keeping_head_and_complete_tail_lines(tmp_path):
    log = tmp_path / "process.log"
    log.write_text("before\n", encoding="utf-8")
    mark = user_files.mark_file(log)

    with log.open("a", encoding="utf-8") as handle:
        handle.write("EARLY_FATAL_ERROR\n")
        handle.write("INFO:noise line with padding\n" * 200)
        handle.write("ERROR:LATE_FATAL_ERROR\n")

    bounded = user_files.read_appended_text(log, mark, max_bytes=160)
    assert "EARLY_FATAL_ERROR" in bounded
    assert "ERROR:LATE_FATAL_ERROR" in bounded
    # Tail drops any cut leading fragment so no INFO line loses its level prefix.
    tail_lines = bounded.splitlines()[1:]
    assert all(
        line.startswith(("INFO:", "ERROR:")) or not line
        for line in tail_lines[-2:]
    )
    assert len(bounded.encode("utf-8")) <= 161


def test_mark_and_read_appended_refuse_symlinks_and_hardlinks(tmp_path):
    target = tmp_path / "secret.txt"
    target.write_text("secret\n", encoding="utf-8")
    symlink = tmp_path / "symlink.log"
    symlink.symlink_to(target)
    hardlink = tmp_path / "hardlink.log"
    os.link(target, hardlink)

    with pytest.raises(OSError):
        user_files.mark_file(symlink)
    with pytest.raises(OSError):
        user_files.mark_file(hardlink)

    regular = tmp_path / "regular.log"
    regular.write_text("ok\n", encoding="utf-8")
    mark = user_files.mark_file(regular)
    regular.unlink()
    regular.symlink_to(target)
    with pytest.raises(OSError):
        user_files.read_appended_text(regular, mark, max_bytes=1024)


def test_read_appended_text_drops_unfinished_previous_line_when_marked_mid_line(tmp_path):
    log = tmp_path / "process.log"
    log.write_text("INFO:prior line without newline", encoding="utf-8")
    mark = user_files.mark_file(log)

    with log.open("a", encoding="utf-8") as handle:
        handle.write(" tail of prior line\nERROR:current call line\n")

    assert (
        user_files.read_appended_text(log, mark, max_bytes=1024)
        == "ERROR:current call line\n"
    )


# --- sharing a build tree read-only with its owning group ---------------------------------------


def test_share_tree_with_group_grants_group_read_strips_write_and_suid_and_skips_links(
    tmp_path,
):
    import stat

    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("private outside\n", encoding="utf-8")
    outside_file.chmod(0o600)

    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    outside_dir.chmod(0o700)

    tree = tmp_path / "build_tree"
    tree.mkdir()
    nested = tree / "nested"
    nested.mkdir()
    gw_dir = tree / "group_writable_dir"
    gw_dir.mkdir()
    regular = nested / "module.py"
    regular.write_text("x = 1\n", encoding="utf-8")
    executable = nested / "run.sh"
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    suid_exec = nested / "suid_bin"
    suid_exec.write_text("#!/bin/sh\n", encoding="utf-8")
    gw_file = nested / "group_writable.txt"
    gw_file.write_text("data\n", encoding="utf-8")
    ww_file = nested / "world_writable.txt"
    ww_file.write_text("world\n", encoding="utf-8")
    # Hard-linked files owned by the build user (e.g. uv cache <-> .venv hardlinks, or a
    # hard-linked setuid binary planted by a build step) must still be normalized.
    uv_cache_file = nested / "uv_cache_entry.py"
    uv_cache_file.write_text("CACHE = 1\n", encoding="utf-8")
    os.link(uv_cache_file, nested / "hardlinked_venv.py")
    suid_hardlink = nested / "suid_hardlink_orig"
    suid_hardlink.write_text("#!/bin/sh\n", encoding="utf-8")
    os.link(suid_hardlink, nested / "suid_hardlink_alias")
    (nested / "link_to_file").symlink_to(outside_file)
    (nested / "link_to_dir").symlink_to(outside_dir, target_is_directory=True)
    fifo = nested / "pipe"
    os.mkfifo(fifo)

    tree.chmod(0o700)
    nested.chmod(0o700)
    gw_dir.chmod(0o777)
    regular.chmod(0o600)
    executable.chmod(0o700)
    suid_exec.chmod(0o4770)
    gw_file.chmod(0o660)
    ww_file.chmod(0o666)
    uv_cache_file.chmod(0o600)
    suid_hardlink.chmod(0o4777)

    outcome = _within(5, lambda: user_files.share_tree_with_group(tree, owner_uid=os.getuid()))
    assert "error" not in outcome

    assert stat.S_IMODE(tree.stat().st_mode) == 0o750
    assert stat.S_IMODE(nested.stat().st_mode) == 0o750
    assert stat.S_IMODE(gw_dir.stat().st_mode) == 0o755
    assert stat.S_IMODE(regular.stat().st_mode) == 0o640
    assert stat.S_IMODE(executable.stat().st_mode) == 0o750
    assert stat.S_IMODE(suid_exec.stat().st_mode) == 0o750
    assert stat.S_IMODE(gw_file.stat().st_mode) == 0o640
    assert stat.S_IMODE(ww_file.stat().st_mode) == 0o644
    # Hard-linked files owned by owner_uid are made group-readable and stripped of setuid/write.
    assert stat.S_IMODE(uv_cache_file.stat().st_mode) == 0o640
    assert stat.S_IMODE((nested / "hardlinked_venv.py").stat().st_mode) == 0o640
    assert stat.S_IMODE(suid_hardlink.stat().st_mode) == 0o755
    assert stat.S_IMODE((nested / "suid_hardlink_alias").stat().st_mode) == 0o755
    # Symlink targets stay untouched.
    assert stat.S_IMODE(outside_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(outside_dir.stat().st_mode) == 0o700


def test_share_tree_with_group_skips_entries_owned_by_another_user(tmp_path):
    import stat

    tree = tmp_path / "foreign_tree"
    tree.mkdir()
    tree.chmod(0o700)
    secret = tree / "other_user.txt"
    secret.write_text("owned by another uid\n", encoding="utf-8")
    secret.chmod(0o600)
    os.link(secret, tree / "other_user_hardlink.txt")

    user_files.share_tree_with_group(tree, owner_uid=os.getuid() + 1)

    assert stat.S_IMODE(tree.stat().st_mode) == 0o700
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600


def test_share_tree_with_group_refuses_symlink_root(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    real.chmod(0o700)
    link = tmp_path / "link_root"
    link.symlink_to(real, target_is_directory=True)

    with pytest.raises(OSError):
        user_files.share_tree_with_group(link, owner_uid=os.getuid())

    assert (real.stat().st_mode & 0o777) == 0o700
