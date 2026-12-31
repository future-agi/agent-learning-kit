import asyncio
import subprocess
import sys
from pathlib import Path

from fi.alk.harness.process_runtime import (
    ProcessRuntimeProvider,
    PopenProcess,
    SpawnedWorldProcess,
)


def test_close_preserves_safe_real_process_output_and_cleans_work(tmp_path):
    work = tmp_path / "work"
    log = work / "worlds" / "w0" / "agent" / "process.log"
    log.parent.mkdir(parents=True)
    with log.open("wb") as stream:
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                'import sys; print("stdout marker secret123"); print("stderr marker", file=sys.stderr)',
            ],
            stdout=stream,
            stderr=stream,
        )
        process.wait(timeout=5)
    provider = ProcessRuntimeProvider(
        generic_artifact_root=tmp_path / "artifacts", secrets_path=tmp_path / "secrets"
    )
    provider._secret_values = {"api_key": "secret123"}
    provider._secrets_loaded = True
    provider._world_handles = {
        0: {"agent": SpawnedWorldProcess("agent", PopenProcess(process, log), 0, 0)}
    }
    asyncio.run(provider.close(work_directory=work))
    retained = list((tmp_path / "artifacts").rglob("*.log"))
    assert retained
    text = "\n".join(path.read_text() for path in retained)
    assert "stdout marker" in text and "stderr marker" in text
    assert "secret123" not in text
    assert not (work / "worlds").exists()
    asyncio.run(provider.close(work_directory=work))
    assert list((tmp_path / "artifacts").rglob("*.log")) == retained


def test_retention_drops_split_credentials_and_rejects_symlinks(tmp_path):
    import pytest
    from fi.alk.harness.process_diagnostics import retain_process_log

    work = tmp_path / "work"
    work.mkdir()
    log = work / "process.log"
    secret = "start" + "z" * 100000 + "finish"
    log.write_text(secret + "\nfinal output\nAuthorization: Bearer unknown\n")
    retain_process_log(
        log, work=work, destination=tmp_path / "artifacts", secrets={"token": secret}
    )
    body = next((tmp_path / "artifacts").rglob("*.log")).read_text()
    assert "final output" in body
    assert "finish" not in body and "unknown" not in body
    assert len(body.encode()) <= 32768
    log.unlink()
    log.symlink_to(tmp_path / "private")
    (tmp_path / "private").write_text("must not read")
    with pytest.raises(OSError):
        retain_process_log(
            log, work=work, destination=tmp_path / "artifacts", secrets={}
        )


def test_retention_collapses_repeated_lines_so_the_real_error_survives(tmp_path):
    from fi.alk.harness.process_diagnostics import (
        _collapse_repeated_lines,
        retain_process_log,
    )

    work = tmp_path / "work"
    work.mkdir()
    log = work / "process.log"
    # A framework's steady chatter: two notices, each repeated back to back and stamped with changing times.
    chatter = "".join(
        f"12:{minute:02d}:{second:02d} INFO stream {kind} not consumed\n"
        for kind in ("byte", "text")
        for minute in range(4)
        for second in range(60)
    )
    log.write_text(
        "starting worker\n"
        "ERROR stt: provider returned 402 Payment Required key=secret123\n"
        + chatter
        + "worker idle\n"
    )
    # A secret whose value is a digit must not split lines that differ only in digits.
    retain_process_log(
        log,
        work=work,
        destination=tmp_path / "artifacts",
        secrets={"k": "secret123", "n": "1"},
    )
    body = next((tmp_path / "artifacts").rglob("*.log")).read_text()
    assert "provider returned 402 Payment Required" in body
    assert "secret123" not in body
    assert body.endswith(
        "[earlier copies of the next line omitted: 239]\n"
        "<redacted>2:03:59 INFO stream byte not consumed\n"
        "[earlier copies of the next line omitted: 239]\n"
        "<redacted>2:03:59 INFO stream text not consumed\n"
        "worker idle\n"
    )
    # A copy among distinct lines stays where it was written; a run of copies keeps its last, with the count.
    assert _collapse_repeated_lines("error 402\nb\nerror 402\nc\n") == (
        "error 402\nb\nerror 402\nc\n"
    )
    copy = "error 402 from the speech provider\n"
    assert _collapse_repeated_lines("b\n" + copy * 10 + "c\n") == (
        "b\n[earlier copies of the next line omitted: 9]\n" + copy + "c\n"
    )


def test_collapsing_keeps_each_traceback_whole_and_its_own_error():
    from fi.alk.harness.process_diagnostics import _collapse_repeated_lines

    frames = 'Traceback (most recent call last):\n  File "/app/agent.py", line 10, in run\n    speak()\n'
    first = frames + "HTTPStatusError: 402 Payment Required\n"
    second = frames + "RuntimeError: session closed\n"
    # Two tracebacks sharing frames are two records; the same traceback twice in a row is one, with its count.
    log = "INFO start\n" + first + "INFO poll\n" + second + second

    assert _collapse_repeated_lines(log) == (
        "INFO start\n"
        + first
        + "INFO poll\n"
        + "[earlier copies of the next 4 lines omitted: 1]\n"
        + second
    )


def test_a_chained_traceback_is_one_record_across_its_blank_lines():
    import traceback

    from fi.alk.harness.process_diagnostics import _collapse_repeated_lines, _records

    def inner():
        raise KeyError("api_key")

    def outer(error):
        try:
            inner()
        except KeyError as cause:
            raise error from cause

    printed = []
    for error in (RuntimeError("config load failed"), ValueError("retry also failed")):
        try:
            outer(error)
        except Exception:
            printed.append(traceback.format_exc())
    assert len(_records(printed[0].splitlines(keepends=True))) == 1
    # The same cause under two different errors stays with each of them.
    collapsed = _collapse_repeated_lines(
        "INFO a\n" + printed[0] + "INFO b\n" + printed[1]
    )
    assert collapsed.count("KeyError: 'api_key'") == 2
    assert "RuntimeError: config load failed" in collapsed
    assert "ValueError: retry also failed" in collapsed


def test_records_that_differ_in_a_status_or_exit_code_are_different_errors():
    from fi.alk.harness.process_diagnostics import _collapse_repeated_lines

    for first, second in (
        (
            "ERROR stt: provider returned HTTP 402 Payment Required",
            "ERROR stt: provider returned HTTP 500 Server Error",
        ),
        ("worker exited with code 1", "worker exited with code 137"),
        (
            '{"level":"error","msg":"stt failed","status_code":402,"ts":"12:00:01"}',
            '{"level":"error","msg":"stt failed","status_code":429,"ts":"12:00:09"}',
        ),
    ):
        collapsed = _collapse_repeated_lines(f"{first}\nINFO poll\n{second}\n")
        assert first in collapsed and second in collapsed, (first, second)


def test_records_that_differ_only_in_times_ids_or_counters_still_collapse():
    from fi.alk.harness.process_diagnostics import _shape

    for first, second in (
        (
            '{"msg":"stt failed","status_code":402,"ts":"2026-11-09T12:00:01.123Z","req":"a1b2c3d4e5f6"}\n',
            '{"msg":"stt failed","status_code":402,"ts":"2026-11-09T12:00:09.456Z","req":"f6e5d4c3b2a1"}\n',
        ),
        ("INFO poll 18342 took 0.53s\n", "INFO poll 18343 took 0.61s\n"),
    ):
        assert _shape([first]) == _shape([second]), (first, second)


def test_poll_lines_with_iso_offset_timestamps_collapse_so_the_root_error_survives(
    tmp_path,
):
    from fi.alk.harness.process_diagnostics import retain_process_log

    work = tmp_path / "work"
    work.mkdir()
    log = work / "process.log"
    # Milliseconds such as .123 sit next to a numeric offset, so they look like a bare code.
    polls = "".join(
        f"2026-11-09T12:{i // 60 % 60:02d}:{i % 60:02d}.{100 + i % 400:03d}+00:00 INFO poll ok\n"
        for i in range(500)
    )
    log.write_text("ERROR stt: provider returned HTTP 402 Payment Required\n" + polls)
    retain_process_log(log, work=work, destination=tmp_path / "artifacts", secrets={})
    body = next((tmp_path / "artifacts").rglob("*.log")).read_text()
    assert "provider returned HTTP 402 Payment Required" in body
    assert "[earlier copies of the next line omitted: 499]" in body


def test_omission_notes_that_outgrow_the_read_still_keep_the_last_root_error(tmp_path):
    import itertools
    import string

    from fi.alk.harness.process_diagnostics import retain_process_log

    work = tmp_path / "work"
    work.mkdir()
    log = work / "process.log"
    # Short lines that each repeat once: every kept line gains a longer omission note.
    words = ("".join(w) for w in itertools.product(string.ascii_lowercase, repeat=3))
    pairs = "".join(f"{word}\n{word}\n" for word in itertools.islice(words, 5000))
    log.write_text(pairs + "ERROR worker: root cause is a missing api key\n")
    assert log.stat().st_size < 48 * 1024
    retain_process_log(log, work=work, destination=tmp_path / "artifacts", secrets={})
    body = next((tmp_path / "artifacts").rglob("*.log")).read_text()
    assert body.endswith("ERROR worker: root cause is a missing api key\n")


def test_poll_lines_with_letter_and_digit_ids_collapse_so_the_root_error_survives(
    tmp_path,
):
    import random
    import string

    from fi.alk.harness.process_diagnostics import retain_process_log

    work = tmp_path / "work"
    work.mkdir()
    log = work / "process.log"
    pick = random.Random(7)
    alphabet = string.ascii_letters + string.digits
    polls = "".join(
        "INFO polling job_"
        + "".join(pick.choice(alphabet) for _ in range(15))
        + str(i % 10)
        + " state=pending\n"
        for i in range(500)
    )
    log.write_text("ERROR stt: provider returned HTTP 402 Payment Required\n" + polls)
    retain_process_log(log, work=work, destination=tmp_path / "artifacts", secrets={})
    body = next((tmp_path / "artifacts").rglob("*.log")).read_text()
    assert "provider returned HTTP 402 Payment Required" in body
    assert "[earlier copies of the next line omitted: 499]" in body


def test_short_names_with_digits_still_tell_two_errors_apart():
    from fi.alk.harness.process_diagnostics import _collapse_repeated_lines

    first = "ModuleNotFoundError: No module named 'boto3client'"
    second = "ModuleNotFoundError: No module named 's3transfer2'"
    collapsed = _collapse_repeated_lines(f"{first}\nINFO poll\n{second}\n")
    assert first in collapsed and second in collapsed


def test_a_long_dash_run_written_by_the_agent_collapses_in_linear_time():
    import time

    from fi.alk.harness.process_diagnostics import _collapse_repeated_lines

    started = time.monotonic()
    _collapse_repeated_lines("a-" * 32000 + "\n")
    assert time.monotonic() - started < 1.0


def test_an_underscore_prefixed_hex_id_collapses_like_any_other_id():
    from fi.alk.harness.process_diagnostics import _collapse_repeated_lines

    lines = "".join(
        f"INFO poll req_{n:010x} state=pending\n"
        for n in range(0x3941907E58, 0x3941907E58 + 10)
    )
    collapsed = _collapse_repeated_lines(lines + "ERROR root cause\n")
    assert "[earlier copies of the next line omitted: 9]" in collapsed


def test_a_nul_byte_in_the_log_does_not_break_collapsing(tmp_path):
    from fi.alk.harness.process_diagnostics import retain_process_log

    work = tmp_path / "work"
    work.mkdir()
    log = work / "process.log"
    log.write_bytes(
        b"binary \x00a\x00 junk\n" * 10
        + b"ERROR worker: root cause is a missing api key\n"
    )
    retain_process_log(log, work=work, destination=tmp_path / "artifacts", secrets={})
    body = next((tmp_path / "artifacts").rglob("*.log")).read_text()
    assert body.endswith("ERROR worker: root cause is a missing api key\n")
    assert "[earlier copies of the next line omitted: 9]" in body


def test_retention_write_failure_does_not_prevent_cleanup(tmp_path, monkeypatch):
    from fi.alk.harness import process_diagnostics

    work = tmp_path / "work"
    log = work / "worlds" / "w0" / "agent" / "process.log"
    log.parent.mkdir(parents=True)
    log.write_text("log")
    provider = ProcessRuntimeProvider(secrets_path=tmp_path / "secrets")

    def fail(*args, **kwargs):
        raise OSError("no space")

    monkeypatch.setattr(process_diagnostics, "retain_process_log", fail)
    asyncio.run(provider.close(work_directory=work))
    assert not (work / "worlds").exists()


def test_reset_retains_generation_before_replacement(tmp_path, monkeypatch):
    from fi.alk.harness import process_runtime as pr
    from test_process_runtime import _manifest, _spawn_context

    manifest = _manifest()
    context = _spawn_context(manifest, bundle_dir=tmp_path, work_directory=tmp_path)
    provider = ProcessRuntimeProvider(
        generic_artifact_root=tmp_path / "artifacts", secrets_path=tmp_path / "secrets"
    )
    provider._diagnostic_work_directory = tmp_path
    provider._secrets_loaded = True
    from dataclasses import replace

    context = replace(context, retain_process_log=provider._retain_process_log)
    log = tmp_path / "worlds" / "w0" / "agent" / "process.log"
    log.parent.mkdir(parents=True)
    log.write_text("first generation\n")
    with log.open("ab") as stream:
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                'import sys; print("reset stderr", file=sys.stderr)',
            ],
            stdout=stream,
            stderr=stream,
        )
        process.wait(timeout=5)
    handle = SpawnedWorldProcess("agent", PopenProcess(process, log), 0, 0)

    class StoppedAfterRetention(Exception):
        pass

    def seal(*args, **kwargs):
        assert process.poll() is not None
        assert any(
            "reset stderr" in path.read_text()
            for path in (tmp_path / "artifacts").rglob("*.log")
        )
        raise StoppedAfterRetention

    monkeypatch.setattr(pr, "_seal_world_store", seal)
    import pytest

    for _ in range(2):
        with pytest.raises(StoppedAfterRetention):
            pr.reset_world(
                manifest,
                0,
                context=context,
                baseline=pr.BuildOutput(bundle_digest=manifest.digest, stores=[]),
                job_shared_handles={},
                existing_handles={"agent": handle},
            )
    assert len(list((tmp_path / "artifacts").rglob("*.log"))) == 2


def test_close_captures_output_flushed_during_termination(tmp_path):
    import time

    work = tmp_path / "work"
    log = work / "worlds" / "w0" / "agent" / "process.log"
    log.parent.mkdir(parents=True)
    script = 'import signal,sys,time; signal.signal(signal.SIGTERM, lambda *_: (print("termination marker", flush=True), sys.exit(0))); print("ready", flush=True); time.sleep(60)'
    with log.open("wb") as stream:
        process = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=stream,
            stderr=stream,
            start_new_session=True,
        )
    try:
        deadline = time.monotonic() + 5
        while "ready" not in log.read_text() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert "ready" in log.read_text()
        provider = ProcessRuntimeProvider(secrets_path=tmp_path / "secrets")
        provider._secrets_loaded = True
        provider._world_handles = {
            0: {"agent": SpawnedWorldProcess("agent", PopenProcess(process, log), 0, 0)}
        }
        asyncio.run(provider.close(work_directory=work))
        assert process.poll() == 0
        assert any(
            "termination marker" in path.read_text()
            for path in (work / "diagnostics").rglob("*.log")
        )
        assert not (work / "worlds").exists()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_current_attempt_evidence_excludes_old_symlink_and_large_logs(tmp_path):
    from fi.alk.harness.process_diagnostics import retained_process_evidence

    old = tmp_path / "old.log"
    old.write_text("OLD")
    current = tmp_path / "current.log"
    current.write_text("missing declared dependency token-secret")
    (tmp_path / "link.log").symlink_to(old)
    (tmp_path / "large.log").write_text("x" * 32769)
    evidence = retained_process_evidence(tmp_path, {old}, {"key": "token-secret"})
    assert "missing declared dependency" in evidence
    assert "token-secret" not in evidence
    assert "OLD" not in evidence
    assert "large.log" not in evidence
    assert "link.log" not in evidence
    assert len(evidence) <= 12000


def test_target_evidence_excludes_build_sidecar_and_old_target_logs(tmp_path):
    from fi.alk.harness.process_diagnostics import retained_process_evidence

    token = "a" * 32
    for name, content in (
        (f"-{token}.log", "BUILD install buildpkg[extra]"),
        (f"worlds-w0-db-{token}.log", "SIDECAR install dbpkg[extra]"),
        (f"worlds-w0-web-{token}.log", "TARGET install webpkg[extra]"),
        (f"worlds-w1-web-{token}.log", "OLD TARGET"),
    ):
        (tmp_path / name).write_text(content)
    evidence = retained_process_evidence(
        tmp_path, {tmp_path / f"worlds-w1-web-{token}.log"}, {}, process_name="web"
    )
    assert "TARGET install webpkg[extra]" in evidence
    assert "BUILD" not in evidence
    assert "SIDECAR" not in evidence
    assert "OLD TARGET" not in evidence


# --- listed files in the source are masked out of the logs the repair model reads ---------------

import json  # noqa: E402
import os  # noqa: E402

import pytest  # noqa: E402

from fi.alk.harness.process_diagnostics import (  # noqa: E402
    MIN_MASKED_LENGTH,
    retained_process_evidence,
    source_secret_masks,
)

_PEM_LINES = [
    "-----BEGIN PRIVATE KEY-----",
    "CANARYKEYLINEONEabcdefghijklmnop0123",
    "CANARYKEYLINETWOqrstuvwxyz9876543210",
    "-----END PRIVATE KEY-----",
]


def _evidence(tmp_path, source, log_text):
    logs = tmp_path / "process-logs"
    logs.mkdir(exist_ok=True)
    (logs / "worlds-w0-agent-" f"{'a' * 32}.log").write_text(log_text)
    return retained_process_evidence(
        logs, set(), {"job_key": "unrelated-job-value"}, masks=source_secret_masks(source)
    )


def _source(tmp_path, files):
    source = tmp_path / "source"
    source.mkdir(exist_ok=True)
    for name, text in files.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return source


@pytest.mark.parametrize(
    "line, leaked",
    [
        ('API_TOKEN="canary-token-quoted-0001"', "canary-token-quoted-0001"),
        ("API_TOKEN='canary-token-single-0002'", "canary-token-single-0002"),
        ("export API_TOKEN=canary-token-export-0003", "canary-token-export-0003"),
        ("export API_TOKEN='canary-token-both-0004'", "canary-token-both-0004"),
        ("API_TOKEN=canary-token-comment-0005 # prod key", "canary-token-comment-0005"),
        ('API_TOKEN="canary-token-qcomment-0006"  # prod', "canary-token-qcomment-0006"),
        ("API_TOKEN=canary-token-spaces-0007   ", "canary-token-spaces-0007"),
        ("api_token: canary-token-colon-0008", "canary-token-colon-0008"),
    ],
)
def test_env_style_values_are_masked_from_process_logs(tmp_path, line, leaked):
    source = _source(tmp_path, {".env": f"PORT=8080\n{line}\n"})
    text = _evidence(tmp_path, source, f"starting with key {leaked} ok\nlistening on 8080\n")
    assert leaked not in text
    assert "<redacted>" in text
    assert "listening on 8080" in text


def test_the_raw_value_as_written_is_masked_too(tmp_path):
    source = _source(tmp_path, {".env": 'API_TOKEN="canary-raw-token-0009" # note\n'})
    text = _evidence(tmp_path, source, 'got "canary-raw-token-0009" # note\n')
    assert "canary-raw-token-0009" not in text


def test_a_pem_printed_whole_is_masked(tmp_path):
    pem = "\n".join(_PEM_LINES) + "\n"
    source = _source(tmp_path, {"deploy/service.pem": pem})
    text = _evidence(tmp_path, source, "key dump:\n" + pem + "done\n")
    assert "CANARYKEYLINE" not in text
    assert "done" in text


def test_a_pem_printed_line_by_line_is_masked(tmp_path):
    source = _source(tmp_path, {"deploy/service.pem": "\n".join(_PEM_LINES) + "\n"})
    log = "line1: " + _PEM_LINES[1] + "\nline2 " + _PEM_LINES[2] + "\n"
    text = _evidence(tmp_path, source, log)
    assert "CANARYKEYLINE" not in text


def test_a_json_key_file_is_masked_whole_and_by_line(tmp_path):
    body = '{\n  "private_key": "canary-json-private-key-0010",\n  "client": "canary-json-client-0011"\n}\n'
    source = _source(tmp_path, {"svc-key.json": body})
    text = _evidence(
        tmp_path, source, 'x "private_key": "canary-json-private-key-0010", y canary-json-client-0011'
    )
    assert "canary-json-private-key-0010" not in text
    assert "canary-json-client-0011" not in text


def test_a_value_under_the_minimum_is_left_alone(tmp_path):
    assert MIN_MASKED_LENGTH == 10
    source = _source(
        tmp_path,
        {".env": "ENABLED=1\nDEBUG=true\nPORT=8080\nHOST=localhost\nDB=127.0.0.1\nSECRET=canary-long-value-0012\n"},
    )
    log = "enabled 1 debug true port 8080 host localhost db 127.0.0.1 canary-long-value-0012\n"
    text = _evidence(tmp_path, source, log)
    assert "enabled 1 debug true port 8080 host localhost db 127.0.0.1" in text
    assert "canary-long-value-0012" not in text
    assert "1" not in source_secret_masks(source) and "localhost" not in source_secret_masks(source)


def test_a_listed_file_reached_through_a_link_is_judged_where_it_resolves(tmp_path):
    outside = tmp_path / "outside.env"
    outside.write_text("API_TOKEN=canary-outside-token-0013\n")
    source = _source(
        tmp_path,
        {
            "real/.env": "API_TOKEN=canary-linked-token-0014\n",
            "notes.txt": "plain notes that are not on the list at all\n",
        },
    )
    # A harmless name that resolves to a listed file inside the root is read as that file.
    os.symlink(source / "real" / ".env", source / "settings.txt")
    # A link that leaves the root is not read. (A listed name that links to an unlisted file inside
    # the root is read: see test_a_listed_name_that_links_to_an_unlisted_file_is_masked.)
    os.symlink(outside, source / "leaving.env")
    os.symlink(tmp_path, source / "up")
    masks = source_secret_masks(source)
    assert "canary-linked-token-0014" in masks
    assert not any("canary-outside-token-0013" in mask for mask in masks)


def test_a_file_not_on_the_list_is_left_alone(tmp_path):
    source = _source(
        tmp_path,
        {
            "app.py": "TOKEN = 'canary-source-code-value-0015'\n",
            "config.yaml": "token: canary-yaml-value-0016\n",
        },
    )
    text = _evidence(tmp_path, source, "canary-source-code-value-0015 canary-yaml-value-0016\n")
    assert "canary-source-code-value-0015" in text and "canary-yaml-value-0016" in text


def test_an_ordinary_log_reads_normally(tmp_path):
    source = _source(tmp_path, {".env": "PORT=8080\nAPI_TOKEN=canary-ordinary-token-0017\n"})
    log = "INFO server booting\nWARNING db slow\nTraceback: ImportError: no module named foo\n"
    text = _evidence(tmp_path, source, log)
    assert log.strip() in text
    assert "<redacted>" not in text


def test_a_listed_file_over_the_size_bound_raises(tmp_path):
    source = _source(tmp_path, {"big/.env": "KEY=" + "canary-big-" * 10000 + "\n", ".env": "K=canary-small-value-0018\n"})
    with pytest.raises(OSError):
        source_secret_masks(source)


def test_a_state_file_over_the_size_bound_is_not_skipped(tmp_path):
    source = _source(tmp_path, {"infra/terraform.tfstate": '{"v": "canary-tfstate-value-0201", "pad": "' + "x" * 70000 + '"}'})
    with pytest.raises(OSError):
        source_secret_masks(source)


def test_listed_files_past_the_total_bound_raise(tmp_path, monkeypatch):
    from fi.alk.harness import process_diagnostics

    monkeypatch.setattr(process_diagnostics, "_MAX_MASKED_TOTAL_BYTES", 100)
    source = _source(tmp_path, {"a/.env": "K=canary-total-value-0202\n" * 3, "b/.env": "K=canary-total-value-0203\n" * 3})
    with pytest.raises(OSError):
        source_secret_masks(source)


def test_a_walk_past_the_entry_bound_raises(tmp_path, monkeypatch):
    from fi.alk.harness import process_diagnostics

    monkeypatch.setattr(process_diagnostics, "_MAX_WALKED_ENTRIES", 5)
    source = _source(tmp_path, {f"data/{n}.txt": "x" for n in range(8)} | {"backend/.env": "K=canary-walk-value-0204\n"})
    with pytest.raises(OSError):
        source_secret_masks(source)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every folder")
def test_a_folder_that_cannot_be_scanned_raises(tmp_path):
    source = _source(tmp_path, {"locked/.env": "K=canary-locked-value-0205\n"})
    (source / "locked").chmod(0)
    try:
        with pytest.raises(OSError):
            source_secret_masks(source)
    finally:
        (source / "locked").chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
def test_a_listed_file_that_cannot_be_read_raises(tmp_path):
    source = _source(tmp_path, {".env": "K=canary-unreadable-value-0206\n"})
    (source / ".env").chmod(0)
    try:
        with pytest.raises(OSError):
            source_secret_masks(source)
    finally:
        (source / ".env").chmod(0o600)


def test_a_listed_name_that_links_to_an_unlisted_file_is_masked(tmp_path):
    source = _source(tmp_path, {"conf/app.txt": "API_TOKEN=canary-linked-name-0207\nPORT=8080\n"})
    os.symlink(source / "conf" / "app.txt", source / ".env")
    text = _evidence(tmp_path, source, "token canary-linked-name-0207 on 8080\n")
    assert "canary-linked-name-0207" not in text and "on 8080" in text


def test_an_unlisted_name_that_links_to_a_listed_file_is_still_masked(tmp_path):
    source = _source(tmp_path, {"real/.env": "API_TOKEN=canary-linked-target-0208\n"})
    os.symlink(source / "real" / ".env", source / "settings.txt")
    assert "canary-linked-target-0208" in source_secret_masks(source)


def test_a_listed_name_that_links_to_a_folder_is_walked_without_leaking_fds(tmp_path):
    source = _source(tmp_path, {"real/.env": "API_TOKEN=canary-folder-link-0214\n"})
    os.symlink(source / "real", source / ".env")
    before = len(os.listdir("/dev/fd"))
    assert "canary-folder-link-0214" in source_secret_masks(source)
    assert len(os.listdir("/dev/fd")) == before


def test_a_listed_folder_symlink_still_masks_files_under_its_link_name(tmp_path):
    source = _source(
        tmp_path,
        {"config/aws/credentials": "aws_secret_access_key=canary-aws-dir-0215\n"},
    )
    os.symlink(source / "config" / "aws", source / ".aws")
    before = len(os.listdir("/dev/fd"))
    assert "canary-aws-dir-0215" in source_secret_masks(source)
    assert len(os.listdir("/dev/fd")) == before


def test_a_listed_folder_symlink_loop_raises_oserror_without_leaking_fds(tmp_path):
    source = _source(tmp_path, {".env": "API_TOKEN=canary-loop-0216\n"})
    os.symlink(".", source / ".aws")
    before = len(os.listdir("/dev/fd"))
    with pytest.raises(OSError):
        source_secret_masks(source)
    assert len(os.listdir("/dev/fd")) == before


def test_an_escaped_pem_in_an_env_value_is_masked_once_expanded(tmp_path):
    body = "\\n".join(["-----BEGIN PRIVATE KEY-----", "CANARYESCAPEDLINEONEabcdefghijkl", "CANARYESCAPEDLINETWOmnopqrstuvwx", "-----END PRIVATE KEY-----"])
    source = _source(tmp_path, {".env": f'FIREBASE_PRIVATE_KEY="{body}"\n'})
    expanded = body.replace("\\n", "\n")
    log = "key:\n" + expanded + "\nline " + "CANARYESCAPEDLINETWOmnopqrstuvwx" + "\ndone\n"
    text = _evidence(tmp_path, source, log)
    assert "CANARYESCAPED" not in text and "done" in text
    (tmp_path / "crlf").mkdir()
    (tmp_path / "tab").mkdir()
    crlf = _source(tmp_path / "crlf", {".env": 'SERVICE_KEY="CANARYCRLFLINEONE0123456789\\r\\nCANARYCRLFLINETWO0123456789"\n'})
    assert "CANARYCRLFLINETWO0123456789" in source_secret_masks(crlf)
    tabbed = _source(tmp_path / "tab", {".env": 'SERVICE_KEY="CANARYTABPARTONE01234\\tCANARYTABPARTTWO01234"\n'})
    assert "CANARYTABPARTONE01234\tCANARYTABPARTTWO01234" in source_secret_masks(tabbed)


def test_an_escaped_quote_in_a_quoted_value_is_handled(tmp_path):
    source = _source(tmp_path, {".env": 'K="ab\\"canary-escaped-quote-0209"\nPORT=8080\n'})
    log = 'got ab"canary-escaped-quote-0209 and canary-escaped-quote-0209 on 8080\n'
    text = _evidence(tmp_path, source, log)
    assert "canary-escaped-quote-0209" not in text and "on 8080" in text


def test_a_json_string_that_is_a_multi_line_pem_is_masked_whole_and_by_line(tmp_path):
    pem = "\n".join(_PEM_LINES)
    source = _source(tmp_path, {"svc-key.json": json.dumps({"private_key": pem, "name": "svc"})})
    masks = source_secret_masks(source)
    assert pem in masks
    assert _PEM_LINES[1] in masks and _PEM_LINES[2] in masks
    text = _evidence(tmp_path, source, "line " + _PEM_LINES[2] + " alone\n")
    assert "CANARYKEYLINETWO" not in text


@pytest.mark.parametrize(
    "name, content, printed",
    [
        (".pgpass", "db.internal:5432:app:appuser:canary-pgpass-field-0210\n", "canary-pgpass-field-0210"),
        (".netrc", "machine host.internal login appuser password canary-netrc-field-0211\n", "canary-netrc-field-0211"),
        (".git-credentials", "https://appuser:canary-gitcred-field-0212@git.internal\n", "canary-gitcred-field-0212"),
    ],
)
def test_a_credential_field_printed_alone_is_masked(tmp_path, name, content, printed):
    source = _source(tmp_path, {name: content})
    text = _evidence(tmp_path, source, f"auth failed with {printed} for appuser\n")
    assert printed not in text


def test_a_value_straddling_the_evidence_cut_is_masked_before_it_is_cut(tmp_path):
    value = "canary-straddle-value-0213"
    source = _source(tmp_path, {".env": f"API_TOKEN={value}\n"})
    log = "x" * (12000 - 12) + value + "\n"
    text = _evidence(tmp_path, source, log)
    assert value[:10] not in text and len(text) <= 12000


# --- a repair needs the model name, the base URL and the environment name to stay readable -------

_TYPICAL_ENV = (
    "MODEL=gpt-4o-mini\nOPENAI_BASE_URL=https://api.openai.com/v1\nAPP_ENV=production\n"
    "SERVER_URL=http://localhost:8000\nREGION=us-east-1\nOPENAI_API_KEY=canary-sk-proj-Ab12Cd34Ef56\n"
)
_TYPICAL_LOG = (
    "INFO:     Uvicorn running on http://localhost:8000 (Press CTRL+C to quit)\n"
    "INFO:     Application startup complete in production mode\n"
    "openai.NotFoundError: The model gpt-4o-mini does not exist (base_url=https://api.openai.com/v1)\n"
    "KeyError: 'OPENAI_API_KEY' and key canary-sk-proj-Ab12Cd34Ef56 leaked\n"
)


def test_a_typical_env_masks_the_key_and_leaves_the_diagnostics_readable(tmp_path):
    source = _source(
        tmp_path, {".env": _TYPICAL_ENV, ".env.example": _TYPICAL_ENV.replace("canary-sk-proj-Ab12Cd34Ef56", "your-key-here-1234")}
    )
    text = _evidence(tmp_path, source, _TYPICAL_LOG)
    for readable in ("gpt-4o-mini", "https://api.openai.com/v1", "http://localhost:8000", "production"):
        assert readable in text
    assert "The model gpt-4o-mini does not exist (base_url=https://api.openai.com/v1)" in text
    assert "canary-sk-proj-Ab12Cd34Ef56" not in text
    assert "key <redacted> leaked" in text


@pytest.mark.parametrize("name", [".env.example", ".env.sample", ".env.template", ".env.dist", "prod.env.example", "creds.json.example"])
def test_a_template_file_builds_no_masks(tmp_path, name):
    source = _source(tmp_path, {name: "API_TOKEN=canary-template-token-0101\nDB_PASSWORD=canary-template-pass-0102\n"})
    text = _evidence(tmp_path, source, "canary-template-token-0101 canary-template-pass-0102\n")
    assert source_secret_masks(source) == frozenset()
    assert "canary-template-token-0101" in text and "canary-template-pass-0102" in text


def test_a_secret_named_setting_with_a_plain_word_is_masked(tmp_path):
    source = _source(tmp_path, {".env": "DB_PASSWORD=correcthorsebattery\nAPIKEY=plainwordsecret\nMODEL=plainwordmodel\n"})
    text = _evidence(tmp_path, source, "pw correcthorsebattery key plainwordsecret model plainwordmodel\n")
    assert "correcthorsebattery" not in text and "plainwordsecret" not in text
    assert "model plainwordmodel" in text


def test_a_token_like_value_under_a_plain_name_is_masked(tmp_path):
    source = _source(
        tmp_path,
        {".env": "SESSION_ID=a1b2c3d4e5f6a7b8c9d0\nBLOB=" + "AbCdEfGhIjKlMnOpQrStUvWxYzAbCdEfGh" + "\nHEX=" + "0" * 32 + "\n"},
    )
    log = "id a1b2c3d4e5f6a7b8c9d0 blob AbCdEfGhIjKlMnOpQrStUvWxYzAbCdEfGh hex " + "0" * 32 + "\n"
    text = _evidence(tmp_path, source, log)
    assert "a1b2c3d4e5f6a7b8c9d0" not in text and "AbCdEfGhIjKl" not in text and "0" * 32 not in text


@pytest.mark.parametrize(
    "value",
    ["postgres://app:canary-pw-0103@db.internal:5432/app", "https://api.example.com/v1?sig=canary0104"],
)
def test_a_url_with_userinfo_or_a_query_is_masked(tmp_path, value):
    source = _source(tmp_path, {".env": f"BACKEND_URL={value}\n"})
    text = _evidence(tmp_path, source, f"connecting to {value} failed\n")
    assert value not in text and "canary" not in text


_SLACK = "https://hooks.slack.com/services/T0FAKE1234/B0FAKE5678/fakeWebhookSecretValue24"
_TELEGRAM = (
    "https://api.telegram.org/bot1234567890:AAHfakeTelegramToken0123456789abcde/sendMessage"
)
_DISCORD = (
    "https://discord.com/api/webhooks/1234567890123/"
    "fake-Discord_Webhook_Token_Value_abcdefghijkl"
)


@pytest.mark.parametrize(
    "line,url",
    [
        (f"SLACK_WEBHOOK_URL={_SLACK}", _SLACK),
        (f"DISCORD_WEBHOOK={_DISCORD}", _DISCORD),
        # Under a name with no secret part: the token in the URL's path still marks it.
        (f"NOTIFY_TARGET={_SLACK}", _SLACK),
        # No webhook marker and no secret name: only the token's shape in the path marks it.
        (f"NOTIFY_BOT={_TELEGRAM}", _TELEGRAM),
    ],
    ids=["slack", "discord", "plain-name", "telegram-path-token"],
)
def test_a_webhook_url_with_its_token_in_the_path_is_masked(tmp_path, line, url):
    source = _source(tmp_path, {".env": line + "\nOPENAI_API_KEY=sk-live-fakefakefake123\n"})
    log = f'HTTP Request: POST {url} "HTTP/1.1 404 Not Found"\n'
    text = _evidence(tmp_path, source, log)
    assert url not in text
    assert "fakeWebhookSecretValue24" not in text and "fake-Discord_Webhook" not in text


@pytest.mark.parametrize(
    "line,logged,token",
    [
        # urllib3 at DEBUG logs the path apart from the host.
        (
            f"SLACK_WEBHOOK_URL={_SLACK}",
            'https://hooks.slack.com:443 "POST /services/T0FAKE1234/B0FAKE5678/fakeWebhookSecretValue24 HTTP/1.1" 404',
            "fakeWebhookSecretValue24",
        ),
        # An access log prints only the path.
        (
            f"NOTIFY_TARGET={_DISCORD}",
            "POST /api/webhooks/1234567890123/fake-Discord_Webhook_Token_Value_abcdefghijkl 404",
            "fake-Discord_Webhook_Token_Value_abcdefghijkl",
        ),
        # httpx lowercases the host and drops the default port before it logs.
        (
            "SLACK_WEBHOOK_URL=https://Hooks.Slack.com/services/T0/B0/fakeWebhookSecretValue24",
            'HTTP Request: POST https://hooks.slack.com/services/T0/B0/fakeWebhookSecretValue24 "404"',
            "fakeWebhookSecretValue24",
        ),
        (
            "DISCORD_WEBHOOK=https://discord.com:443/api/webhooks/1/fake-Discord_Webhook_Token_Value_abcdefghijkl",
            'HTTP Request: POST https://discord.com/api/webhooks/1/fake-Discord_Webhook_Token_Value_abcdefghijkl "404"',
            "fake-Discord_Webhook_Token_Value_abcdefghijkl",
        ),
        # A letters-only token under a webhook name: the name marks it.
        (
            "SLACK_WEBHOOK_URL=https://hooks.slack.com/services/T0/B0/abcdefghijklmnopqrstuvwx",
            "POST /services/T0/B0/abcdefghijklmnopqrstuvwx 404",
            "abcdefghijklmnopqrstuvwx",
        ),
        # urllib3 prints the query percent-encoded: an Azure SAS sig ends in %3D.
        (
            "BLOB_URL=https://acct.blob.core.windows.net/c?sv=2022-11-02&sp=r&sig=AbCd%2BEfGh%2FIjKlMnOpQrStUvWxYz0123456789ab%3D",
            'https://acct.blob.core.windows.net:443 "GET /c?sv=2022-11-02&sp=r&sig=AbCd%2BEfGh%2FIjKlMnOpQrStUvWxYz0123456789ab%3D HTTP/1.1" 200',
            "AbCd%2BEfGh",
        ),
        # A token used as the URL's username.
        (
            "REPO=https://ghp_fakeGithubToken0123456789abcd@github.com/o/r.git",
            "cloning from ghp_fakeGithubToken0123456789abcd@github.com/o/r.git",
            "ghp_fakeGithubToken0123456789abcd",
        ),
        # A token in the fragment.
        (
            "CALLBACK=https://app.example.test/cb#access_token=fakeFragmentToken12345",
            "redirect to https://app.example.test/cb#access_token=fakeFragmentToken12345",
            "fakeFragmentToken12345",
        ),
    ],
    ids=[
        "urllib3-path", "path-only", "host-case", "default-port", "letters-under-name",
        "sas-encoded", "username-token", "fragment",
    ],
)
def test_a_secret_urls_token_is_masked_however_the_log_prints_it(tmp_path, line, logged, token):
    source = _source(tmp_path, {".env": line + "\n"})
    text = _evidence(tmp_path, source, logged + "\n")
    assert token not in text


@pytest.mark.parametrize(
    "url",
    [
        "https://api.example.com/v1/chat/completions",
        "https://huggingface.co/meta-llama/Llama-3.1-8B-Instruct",
        "https://api.openai.com/v1/models/gpt-4o-mini-2024-07-18",
        "https://generativelanguage.googleapis.com/v1/models/gemini-2.0-flash-001",
        "https://aiplatform.googleapis.com/v1/projects/my-project-123456/locations/us-central1",
        "https://api-inference.huggingface.co/models/meta-llama/Meta-Llama-3-8B-Instruct",
        "https://api.anthropic.com/v1/models/claude-3-5-sonnet-20241022",
        "https://api.anthropic.com/v1/models/claude-sonnet-4-20250514",
        "https://huggingface.co/deepseek-ai/DeepSeek-R1-Distill-Qwen-32B",
        "https://huggingface.co/meta-llama/Llama-4-Maverick-17B-128E-Instruct-FP8",
    ],
    ids=[
        "plain", "hf-model", "openai-model", "gemini-model", "vertex-project",
        "meta-llama-3", "claude-3-5", "claude-sonnet-4", "deepseek", "llama-4-maverick",
    ],
)
def test_a_url_with_a_model_or_plain_path_is_left_alone(tmp_path, url):
    # A model-not-found 404 names the model's URL; the repair has to read it.
    source = _source(tmp_path, {".env": f"MODEL_URL={url}\n"})
    text = _evidence(tmp_path, source, f"calling {url}\n")
    assert url in text


def test_ordinary_query_values_and_usernames_stay_readable(tmp_path):
    # Only a value with a secret's shape, or under a secret parameter name, is masked on its own.
    source = _source(
        tmp_path,
        {
            ".env": "FLAGS_URL=https://flags.example.com/api/v1?environment=production&format=json\n"
            "DATABASE_URL=postgresql://application:hunter2pw-longer@db:5432/agent?sslmode=verify-full\n"
        },
    )
    line = "starting in production mode; connecting as application with sslmode verify-full\n"
    text = _evidence(tmp_path, source, line)
    assert "production" in text and "application" in text and "verify-full" in text
    assert "hunter2pw-longer" not in _evidence(tmp_path, source, "password hunter2pw-longer\n")


def test_a_letters_only_webhook_token_under_a_plain_name_is_masked(tmp_path):
    url = "https://hooks.slack.com/services/T0FAKE1234/B0FAKE5678/FakeWebhookSecretValueAbCd"
    source = _source(tmp_path, {".env": f"NOTIFY_TARGET={url}\n"})
    text = _evidence(tmp_path, source, f"POST {url} 404\n")
    assert "FakeWebhookSecretValueAbCd" not in text


def test_a_hooks_path_setting_is_not_taken_for_a_secret(tmp_path):
    source = _source(tmp_path, {".env": "GIT_HOOKS_PATH=.githooks/shared-local\n"})
    text = _evidence(tmp_path, source, "hooks from .githooks/shared-local\n")
    assert ".githooks/shared-local" in text


def test_a_webhook_split_over_short_segments_is_masked(tmp_path):
    url = "https://hooks.zapier.com/hooks/catch/1234567/ab9cdef1/"
    source = _source(tmp_path, {".env": f"NOTIFY_TARGET={url}\n"})
    text = _evidence(tmp_path, source, "POST /hooks/catch/1234567/ab9cdef1/ 404\n")
    assert "1234567/ab9cdef1" not in text


_CERT = (
    "-----BEGIN CERTIFICATE-----\n" + ("MIIBszCCAVmgAwIBAgIUQ0FOQVJZ" * 2 + "\n") * 20
    + "-----END CERTIFICATE-----\n"
)


@pytest.mark.parametrize(
    "path,body",
    [
        ("certs/cacert.pem", _CERT * 60),
        ("models/tokenizer.json", '{"model": {"vocab": {' + ", ".join(f'"w{i}": {i}' for i in range(9000)) + "}}}"),
    ],
    ids=["ca-bundle", "tokenizer"],
)
def test_a_large_public_listed_file_does_not_withhold_the_evidence(tmp_path, path, body):
    # A CA bundle and a tokenizer hold nothing secret, so their size doesn't stop the masks.
    (tmp_path / path).parent.mkdir(parents=True)
    (tmp_path / path).write_text(body)
    (tmp_path / ".env").write_text("API_KEY=canary-public-files-0071\n")
    assert len(body.encode()) > 64 * 1024
    assert "canary-public-files-0071" in source_secret_masks(tmp_path)


def test_a_commented_ca_bundle_does_not_withhold_the_evidence(tmp_path):
    # certifi's and curl's bundles carry # comments between the certificates.
    bundle = "".join(f"# Issuer: CN=Example Root {i}\n# Label: \"Example {i}\"\n" + _CERT for i in range(60))
    (tmp_path / "package" / "certifi").mkdir(parents=True)
    (tmp_path / "package" / "certifi" / "cacert.pem").write_text(bundle)
    (tmp_path / ".env").write_text("API_KEY=canary-public-files-0072\n")
    assert len(bundle.encode()) > 64 * 1024
    assert "canary-public-files-0072" in source_secret_masks(tmp_path)


def test_a_large_pem_holding_a_private_key_still_fails_closed(tmp_path):
    (tmp_path / "certs").mkdir()
    (tmp_path / "certs" / "bundle.pem").write_text(
        _CERT * 60 + "-----BEGIN PRIVATE KEY-----\nCANARYKEY\n-----END PRIVATE KEY-----\n"
    )
    with pytest.raises(OSError):
        source_secret_masks(tmp_path)


def test_a_line_of_an_env_file_that_is_not_a_setting_is_masked_like_a_line(tmp_path):
    source = _source(
        tmp_path,
        {".env": 'PRIVATE_BLOB="-----BEGIN KEY-----\nCANARYPEMLINE0105abcdefghijklmnop\nAAAAB3NzaC1yc2EAAAADAQABAA==\n-----END KEY-----"\n'},
    )
    text = _evidence(tmp_path, source, "line CANARYPEMLINE0105abcdefghijklmnop and AAAAB3NzaC1yc2EAAAADAQABAA==\n")
    assert "CANARYPEMLINE" not in text and "AAAAB3NzaC1yc2E" not in text


def test_a_long_line_of_spaces_builds_the_masks_quickly(tmp_path):
    # One .env line just under the 64 KiB bound, mostly spaces: the masks are built on every
    # failed repair attempt, so building them must stay linear in the line's length.
    import time

    (tmp_path / ".env").write_text("A=x" + " " * 65000 + "y\nAPI_KEY=canary-key-QWERTY-12345\n")
    started = time.perf_counter()
    masks = source_secret_masks(tmp_path)
    took = time.perf_counter() - started
    assert "canary-key-QWERTY-12345" in masks
    assert took < 1.0, took


def test_retained_log_drops_a_derived_world_role_password(tmp_path):
    from fi.alk.harness import process_runtime as pr

    credentials = {
        "db": pr.EngineCredentials("harness", "superpw", world_secret="s" * 64)
    }
    derived = pr.world_role(credentials["db"], 0).password
    work = tmp_path / "work"
    log = work / "worlds" / "w0" / "agent" / "process.log"
    log.parent.mkdir(parents=True)
    log.write_text(f"connect failed postgres://alk_w0:{derived}@127.0.0.1:5432/w0\n")
    provider = ProcessRuntimeProvider(
        generic_artifact_root=tmp_path / "artifacts", secrets_path=tmp_path / "secrets"
    )
    provider._secrets_loaded = True
    provider._diagnostic_work_directory = work
    provider._diagnostic_engine_secrets = pr._engine_diagnostic_secrets(credentials, 2)
    provider._retain_process_log(log)
    text = next((tmp_path / "artifacts").rglob("*.log")).read_text()
    assert derived not in text
    assert "connect failed" in text and "@127.0.0.1:5432/w0" in text


def _retained(tmp_path: Path, text: str) -> str:
    from fi.alk.harness.process_diagnostics import retain_process_log

    work = tmp_path / "work"
    work.mkdir()
    log = work / "process.log"
    log.write_text(text)
    retain_process_log(log, work=work, destination=tmp_path / "artifacts", secrets={})
    return next((tmp_path / "artifacts").rglob("*.log")).read_text()


def test_a_java_exception_keeps_its_own_cause_when_a_later_one_shares_it(tmp_path):
    cause = "Caused by: java.net.ConnectException: Connection refused\n\tat Client.connect(Client.java:42)\n"
    first = (
        "java.lang.IllegalStateException: booking failed\n\tat Booking.book(Booking.java:10)\n"
        + cause
    )
    second = (
        "java.lang.IllegalArgumentException: bad slot\n\tat Booking.slot(Booking.java:20)\n"
        + cause
    )

    body = _retained(tmp_path, first + "INFO retrying\n" + second)

    assert first in body and second in body
    assert "omitted" not in body


def test_a_go_panic_keeps_its_goroutine_and_frames_when_a_later_panic_repeats_them(
    tmp_path,
):
    def panic(message: str, line: int) -> str:
        return f"panic: {message}\n\ngoroutine 1 [running]:\nmain.main()\n\t/app/main.go:{line} +0x1d\n"

    first, second = panic("booking failed", 10), panic("bad slot", 20)
    body = _retained(tmp_path, first + second)

    assert first in body and second in body


def test_a_python_traceback_still_keeps_its_own_frames_and_error(tmp_path):
    frames = 'Traceback (most recent call last):\n  File "/app/agent.py", line 10, in run\n    speak()\n'
    first, second = (
        frames + "HTTPStatusError: 402 Payment Required\n",
        frames + "RuntimeError: session closed\n",
    )

    body = _retained(tmp_path, first + "INFO poll\n" + second)

    assert first in body and second in body


def test_names_with_digits_are_compared_as_written(tmp_path):
    """Short numbers and names are not volatile: gpt-4 and gpt-5 stay two records, and so do attempt-1, -2 and -3,
    while the same line repeated back to back collapses."""
    retries = "".join(
        f"WARN retry attempt-{n} for model gpt-{n + 3}\n" for n in (1, 2, 3)
    )
    repeated = "WARN still waiting for gpt-4\n" * 3

    body = _retained(tmp_path, retries + repeated)

    assert retries in body
    assert body.endswith(
        "[earlier copies of the next line omitted: 2]\nWARN still waiting for gpt-4\n"
    )


def test_a_logged_exception_stays_under_its_own_message(tmp_path):
    """SLF4J and logback print the message, then the exception unindented, then its frames: two messages that
    share the exception each keep it."""
    exception = "java.net.ConnectException: Connection refused\n\tat Client.connect(Client.java:42)\n"
    first = "ERROR c.e.Booking - booking failed for slot A\n" + exception
    second = "ERROR c.e.Refund - refund failed for order 7\n" + exception

    body = _retained(tmp_path, first + second)

    assert first in body and second in body
    assert "omitted" not in body


def test_a_rust_panic_keeps_its_own_location_and_message(tmp_path):
    first = "thread 'main' panicked at src/main.rs:5:9:\nbooking failed\n"
    second = "thread 'main' panicked at src/main.rs:12:9:\nbad slot\n"

    body = _retained(tmp_path, first + second)

    assert first in body and second in body


def test_the_same_error_thrown_from_two_places_stays_two_records(tmp_path):
    first = "Error: boom\n    at run (/app/index.js:3:9)\n"
    second = "Error: boom\n    at run (/app/index.js:9:9)\n"

    body = _retained(tmp_path, first + second)

    assert first in body and second in body
    assert "omitted" not in body


def test_a_go_panic_keeps_its_created_by_frame(tmp_path):
    def panic(message: str) -> str:
        return (
            f"panic: {message}\n\ngoroutine 7 [running]:\nmain.worker()\n\t/app/main.go:10 +0x1d\n"
            "created by main.main in goroutine 1\n\t/app/main.go:4 +0x25\nexit status 2\n"
        )

    first, second = panic("booking failed"), panic("bad slot")
    body = _retained(tmp_path, first + second)

    assert first in body and second in body


def test_a_bare_status_code_keeps_two_errors_apart_inside_chatter(tmp_path):
    text = "".join(
        f"INFO poll\nERROR upstream returned {code}\n" for code in (404, 500, 404, 500)
    )

    body = _retained(tmp_path, text)

    # Read as one record, the two codes would collapse into the last 500 with the polling around them.
    assert "returned 404" in body and "returned 500" in body


def test_the_last_line_without_a_newline_is_still_a_copy_of_the_ones_before():
    from fi.alk.harness.process_diagnostics import _collapse_repeated_lines

    line = "INFO poll state=pending"
    assert (
        _collapse_repeated_lines(f"{line}\n" * 10 + line)
        == f"[earlier copies of the next line omitted: 10]\n{line}"
    )
    assert (
        _collapse_repeated_lines(f"{line}\r\n" * 10 + f"{line}\n")
        == f"[earlier copies of the next line omitted: 10]\n{line}\n"
    )


def _retained_bytes(tmp_path, content: bytes) -> str:
    from fi.alk.harness.process_diagnostics import retain_process_log

    work = tmp_path / "work"
    work.mkdir()
    log = work / "process.log"
    log.write_bytes(content)
    retain_process_log(log, work=work, destination=tmp_path / "artifacts", secrets={})
    return next((tmp_path / "artifacts").rglob("*.log")).read_text()


def test_a_root_error_followed_by_megabytes_of_one_repeated_line_survives(tmp_path):
    root = b"ERROR stt: provider returned HTTP 402 Payment Required\n"
    noise = b"INFO stream byte not consumed\n" * 70_000  # about 2 MB, far past 64 KiB

    body = _retained_bytes(tmp_path, b"starting worker\n" + root + noise)

    assert root.decode() in body
    assert body.endswith(
        "[earlier copies of the next line omitted: 69999]\n"
        "INFO stream byte not consumed\n"
    )


def test_many_short_distinct_repeated_pairs_never_push_out_the_root_error(tmp_path):
    import itertools
    import string

    root = b"ERROR worker: root cause is a missing api key\n"
    words = (
        "".join(one) for one in itertools.product(string.ascii_lowercase, repeat=3)
    )
    pairs = b"".join(
        f"{word}\n{word}\n".encode() for word in itertools.islice(words, 700)
    )

    body = _retained_bytes(tmp_path, root + pairs)

    # Each pair is shorter than a note would be, so it stays as written, and the whole log fits.
    assert body == (root + pairs).decode()


def test_a_root_error_before_more_repeated_noise_than_the_scan_reads_survives(tmp_path):
    """The root error, then more of one repeated line than the last _SCANNED_BYTES hold: the scan moves back past
    the run that reaches into its window, so the run collapses and the error before it is kept."""
    from fi.alk.harness import process_diagnostics

    root = b"ERROR stt: provider returned HTTP 402 Payment Required\n"
    line = b"INFO poll pending\n"
    noise = line * (process_diagnostics._SCANNED_BYTES // len(line) + 100_000)
    assert len(noise) > process_diagnostics._SCANNED_BYTES

    body = _retained_bytes(tmp_path, b"starting worker\n" + root + noise)

    assert root.decode() in body
    assert body.endswith("INFO poll pending\n")


def test_a_root_error_before_more_repeated_multiline_records_than_the_scan_reads_survives(tmp_path):
    """The same, for a repeated record of a header and an indented continuation: the scan moves back a whole
    record at a time, as the collapse groups them, so the error before the run is kept."""
    from fi.alk.harness import process_diagnostics

    root = b"ERROR root HTTP 402\n"
    record = b"INFO poll pending\n  detail still pending\n"
    noise = record * 500_000
    assert len(noise) > process_diagnostics._SCANNED_BYTES

    body = _retained_bytes(tmp_path, root + noise)

    assert root.decode() in body
    assert body.endswith(
        "[earlier copies of the next 2 lines omitted: 499999]\n"
        "INFO poll pending\n  detail still pending\n"
    )


class _CountingReads:
    """A log stream that counts the bytes read from it."""

    def __init__(self, stream):
        self._stream = stream
        self.read_bytes = 0

    def read(self, size=-1):
        data = self._stream.read(size)
        self.read_bytes += len(data)
        return data

    def readline(self, size=-1):
        data = self._stream.readline(size)
        self.read_bytes += len(data)
        return data

    def seek(self, *args):
        return self._stream.seek(*args)

    def tell(self):
        return self._stream.tell()


def test_a_repeated_run_longer_than_the_back_scan_cap_falls_back_to_the_plain_window(tmp_path, monkeypatch):
    """A crash loop that writes one line far longer than the back-scan cap: the walk back stops at the cap, reading
    a bounded amount, and the plain window is read instead of the whole log."""
    from fi.alk.harness import process_diagnostics

    monkeypatch.setattr(process_diagnostics, "_SCANNED_BYTES", 64 * 1024)
    monkeypatch.setattr(process_diagnostics, "_MAX_BACK_SCAN_BYTES", 256 * 1024)
    line = b"2026-12-01T08:12:01.123Z ERROR worker crashed, restarting in 1s\n"
    log = tmp_path / "process.log"
    log.write_bytes(b"ERROR stt: provider returned HTTP 402 Payment Required\n" + line * (8 * 1024 * 1024 // len(line)))
    size = log.stat().st_size

    with log.open("rb") as raw:
        stream = _CountingReads(raw)
        offset = process_diagnostics._scan_start(stream, size)

    assert offset == size - process_diagnostics._SCANNED_BYTES
    window_and_cap = process_diagnostics._SCANNED_BYTES + process_diagnostics._MAX_BACK_SCAN_BYTES
    assert stream.read_bytes <= window_and_cap + 2 * process_diagnostics._BACK_CHUNK


def test_a_long_chain_of_tracebacks_is_split_in_linear_work():
    """Chained-cause lines and Traceback headers alternating make one growing record: each header looks only at the
    line before it, so the work grows with the lines, not with their square."""
    from fi.alk.harness.process_diagnostics import _records

    calls = 0

    class _Line(str):
        def strip(self, *args):
            nonlocal calls
            calls += 1
            return str.strip(self, *args)

    pairs = 2000
    lines = [_Line("Traceback (most recent call last):\n")]
    for _ in range(pairs):
        lines += [
            _Line('  File "app.py", line 1, in run\n'),
            _Line("ValueError: bad input\n"),
            _Line("\n"),
            _Line("The above exception was the direct cause of the following exception:\n"),
            _Line("\n"),
            _Line("Traceback (most recent call last):\n"),
        ]
    lines.append(_Line("RuntimeError: gave up\n"))

    assert len(_records(lines)) == 1
    assert calls < 5 * len(lines)


def test_large_committed_claude_skills_docs_and_symlinks_do_not_withhold_evidence(
    tmp_path: Path,
) -> None:
    """Committed `.claude/skills/` docs (including symlinked `.agents/skills/` trees) are public
    repo docs and must not trip the secret-mask byte cap, while real secrets remain masked."""
    source = _source(
        tmp_path,
        {
            ".env": "API_KEY=canary-claude-skills-0301\n",
            "examples/demo/.claude/skills/reskin/templates.md": "# Template\n" + ("x" * 95_000),
            "examples/demo/.claude/docs/architecture.md": "# Arch\n" + ("y" * 70_000),
            ".agents/skills/ui-ux/data/styles.csv": "name,value\n" + ("row,val\n" * 15_000),
        },
    )
    (source / ".claude" / "skills").mkdir(parents=True)
    os.symlink(
        source / ".agents" / "skills" / "ui-ux",
        source / ".claude" / "skills" / "ui-ux",
    )

    masks = source_secret_masks(source)
    assert "canary-claude-skills-0301" in masks


def test_claude_settings_and_secret_files_inside_claude_skills_still_fail_closed(
    tmp_path: Path,
) -> None:
    """`.claude/settings.json`, secret-named files inside `.claude/skills/`, and symlinks from
    `.claude/skills/` to secret paths must still be masked and fail closed when oversized."""
    for name in ("case1", "case2", "case3", "case4"):
        (tmp_path / name).mkdir()
    s1 = _source(
        tmp_path / "case1",
        {
            ".claude/settings.json": '{"token": "canary-claude-settings-0302"}',
            ".claude/skills/demo/.env": "SECRET_KEY=canary-claude-nested-env-0303\n",
        },
    )
    masks = source_secret_masks(s1)
    assert "canary-claude-settings-0302" in masks
    assert "canary-claude-nested-env-0303" in masks

    s2 = _source(
        tmp_path / "case2",
        {".claude/settings.json": '{"pad": "' + ("z" * 70_000) + '"}'},
    )
    with pytest.raises(OSError):
        source_secret_masks(s2)

    s3 = _source(
        tmp_path / "case3",
        {".claude/skills/demo/.env": "SECRET_KEY=" + ("a" * 70_000) + "\n"},
    )
    with pytest.raises(OSError):
        source_secret_masks(s3)

    s4 = _source(
        tmp_path / "case4",
        {".aws/credentials": "aws_secret_access_key=canary-aws-link-0304\n"},
    )
    (s4 / ".claude" / "skills").mkdir(parents=True)
    os.symlink(s4 / ".aws" / "credentials", s4 / ".claude" / "skills" / "readme.md")
    assert "canary-aws-link-0304" in source_secret_masks(s4)

    # Secrets embedded inside a large `.claude/skills/` doc are still extracted and masked.
    (tmp_path / "case5").mkdir()
    s5 = _source(
        tmp_path / "case5",
        {
            ".claude/skills/README.md": (
                "# Docs\n"
                + ("plain documentation line\n" * 4000)
                + "API_TOKEN=canary-doc-secret-0305\n"
                + "- API_KEY=canary-md-list-secret-0308\n"
                + "> - API_KEY=canary-nested-md-0309\n"
                + "- API_KEY: `canary-backtick-0310`\n"
                + "- API_KEY: `canary-comment-secret-0312` # production key\n"
                + '{"API_KEY": "canary-json-doc-secret-0313"}\n'
                + '{"API_KEY": "canary\'s-quote-secret-0314"}\n'
                + '{"API_KEY": "canary\\"escaped-secret-0315"}\n'
                + "Authorization: Bearer canary-bearer-token-0306\n"
                + "Webhook: https://hooks.slack.com/services/T12345678/B12345678/SecretHook0307\n"
            )
        },
    )
    s5_masks = source_secret_masks(s5)
    assert "canary-doc-secret-0305" in s5_masks
    assert "canary-md-list-secret-0308" in s5_masks
    assert "canary-nested-md-0309" in s5_masks
    assert "canary-backtick-0310" in s5_masks
    assert "canary-comment-secret-0312" in s5_masks
    assert "canary-json-doc-secret-0313" in s5_masks
    assert "canary's-quote-secret-0314" in s5_masks
    assert 'canary"escaped-secret-0315' in s5_masks
    assert "canary-bearer-token-0306" in s5_masks
    assert "services/T12345678/B12345678/SecretHook0307" in s5_masks

    # A large `.claude/skills/` file containing a PEM private key still fails closed.
    (tmp_path / "case6").mkdir()
    s6 = _source(
        tmp_path / "case6",
        {
            ".claude/skills/leak.md": ("x" * 70_000)
            + "\n-----BEGIN PRIVATE KEY-----\nCANARY\n-----END PRIVATE KEY-----\n"
        },
    )
    with pytest.raises(OSError):
        source_secret_masks(s6)
def test_node_native_addon_refused_from_unlocked_manifest(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import BundleAuthorError, _plan_node_process

    src = tmp_path / "node_unlocked"
    src.mkdir()
    (src / "server.js").write_text("console.log('ok');\n", encoding="utf-8")
    (src / "package.json").write_text(
        json.dumps(
            {
                "name": "native-demo",
                "dependencies": {"sqlite3": "^5.1.7"},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(
        BundleAuthorError, match="runtime_node_native_addon_unsupported"
    ) as exc:
        _plan_node_process(
            src,
            name="agent",
            root=src,
            run_override=["node", "server.js"],
            control=True,
            needs_secrets=False,
        )
    assert "sqlite3" in str(exc.value)


def test_node_native_addon_refused_from_package_lock_with_custom_and_known(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import BundleAuthorError, _plan_node_process

    src = tmp_path / "node_npm_lock"
    src.mkdir()
    (src / "server.js").write_text("console.log('ok');\n", encoding="utf-8")
    (src / "package.json").write_text(
        json.dumps(
            {
                "name": "demo",
                "dependencies": {
                    "bcrypt": "^5.1.1",
                    "better-sqlite3": "^12.10.0",
                    "isolated-vm": "^6.1.0",
                    "custom-native-ext": "^1.0.0",
                },
            }
        ),
        encoding="utf-8",
    )
    (src / "package-lock.json").write_text(
        json.dumps(
            {
                "name": "demo",
                "lockfileVersion": 3,
                "packages": {
                    "": {
                        "name": "demo",
                        "dependencies": {
                            "bcrypt": "^5.1.1",
                            "better-sqlite3": "^12.10.0",
                            "isolated-vm": "^6.1.0",
                            "custom-native-ext": "^1.0.0",
                        },
                    },
                    "node_modules/bcrypt": {
                        "version": "5.1.1",
                        "hasInstallScript": True,
                    },
                    "node_modules/better-sqlite3": {
                        "version": "12.10.0",
                        "hasInstallScript": True,
                    },
                    "node_modules/isolated-vm": {
                        "version": "6.1.0",
                        "hasInstallScript": True,
                    },
                    "node_modules/custom-native-ext": {
                        "version": "1.0.0",
                        "hasInstallScript": True,
                        "dependencies": {"prebuild-install": "^7.1.2"},
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(
        BundleAuthorError, match="runtime_node_native_addon_unsupported"
    ) as exc:
        _plan_node_process(
            src,
            name="agent",
            root=src,
            run_override=["node", "server.js"],
            control=True,
            needs_secrets=False,
        )
    msg = str(exc.value)
    assert "bcrypt" in msg
    assert "better-sqlite3" in msg
    assert "isolated-vm" in msg
    assert "custom-native-ext" in msg


def test_node_native_addon_allows_prebuilt_versions_optional_dev_and_non_native(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_node_process

    src = tmp_path / "node_clean"
    src.mkdir()
    (src / "server.js").write_text("console.log('ok');\n", encoding="utf-8")
    (src / "package.json").write_text(
        json.dumps(
            {
                "name": "clean-demo",
                "dependencies": {
                    "protobufjs": "^7.2.0",
                    "bcrypt": "^6.0.0",
                    "argon2": "^0.44.0",
                    "zeromq": "^6.1.2",
                    "better-sqlite3": "^13.0.0",
                    "isolated-vm": "^6.1.2",
                    "onnxruntime-node": "^1.21.0",
                    "keccak": "^3.0.4",
                    "dockerode": "^4.0.2",
                },
                "devDependencies": {"sqlite3": "^5.1.7"},
            }
        ),
        encoding="utf-8",
    )
    (src / "package-lock.json").write_text(
        json.dumps(
            {
                "name": "clean-demo",
                "lockfileVersion": 3,
                "packages": {
                    "": {
                        "name": "clean-demo",
                        "dependencies": {
                            "protobufjs": "^7.2.0",
                            "bcrypt": "^6.0.0",
                            "argon2": "^0.44.0",
                            "zeromq": "^6.1.2",
                            "better-sqlite3": "^13.0.0",
                            "isolated-vm": "^6.1.2",
                            "onnxruntime-node": "^1.21.0",
                            "keccak": "^3.0.4",
                            "dockerode": "^4.0.2",
                        },
                    },
                    "node_modules/protobufjs": {
                        "version": "7.2.0",
                        "hasInstallScript": True,
                        "dependencies": {"long": "^5.0.0"},
                    },
                    "node_modules/bcrypt": {
                        "version": "6.0.0",
                        "hasInstallScript": True,
                        "dependencies": {"node-addon-api": "^8.3.0"},
                    },
                    "node_modules/argon2": {
                        "version": "0.44.0",
                        "hasInstallScript": True,
                        "dependencies": {"node-gyp-build": "^4.8.4"},
                    },
                    "node_modules/zeromq": {
                        "version": "6.1.2",
                        "hasInstallScript": True,
                        "dependencies": {"node-gyp-build": "^4.8.4"},
                    },
                    "node_modules/better-sqlite3": {
                        "version": "13.2.0",
                        "hasInstallScript": True,
                        "dependencies": {"bindings": "^1.5.0"},
                    },
                    "node_modules/isolated-vm": {
                        "version": "6.2.0",
                        "hasInstallScript": True,
                        "dependencies": {"node-addon-api": "^8.3.0"},
                    },
                    "node_modules/onnxruntime-node": {
                        "version": "1.21.0",
                    },
                    "node_modules/keccak": {
                        "version": "3.0.4",
                        "hasInstallScript": True,
                        "dependencies": {"node-gyp-build": "^4.8.0"},
                    },
                    "node_modules/dockerode": {
                        "version": "4.0.2",
                        "optionalDependencies": {"cpu-features": "^0.0.10"},
                    },
                    "node_modules/cpu-features": {
                        "version": "0.0.10",
                        "optional": True,
                        "hasInstallScript": True,
                        "dependencies": {"node-gyp": "^9.0.0"},
                    },
                    "node_modules/fsevents": {
                        "version": "2.3.3",
                        "optional": True,
                        "hasInstallScript": True,
                        "dependencies": {"node-gyp": "^9.0.0"},
                    },
                    "node_modules/sqlite3": {
                        "version": "5.1.7",
                        "dev": True,
                        "hasInstallScript": True,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    planned = _plan_node_process(
        src,
        name="agent",
        root=src,
        run_override=["node", "server.js"],
        control=True,
        needs_secrets=False,
    )
    assert any("--ignore-scripts" in cmd for cmd in planned.build_commands)


def test_node_native_addon_refused_in_pnpm_and_yarn_lockfiles(tmp_path: Path) -> None:
    from fi.alk.harness.node_native_addons import (
        NodeNativeAddonError,
        ensure_no_node_native_addons,
    )

    pnpm_lock = tmp_path / "pnpm-lock.yaml"
    pnpm_lock.write_text(
        "lockfileVersion: '9.0'\n"
        "importers:\n"
        "  .:\n"
        "    dependencies:\n"
        "      custom-addon:\n"
        "        specifier: ^1.0.0\n"
        "        version: 1.0.0\n"
        "packages:\n"
        "  custom-addon@1.0.0:\n"
        "    requiresBuild: true\n"
        "snapshots:\n"
        "  custom-addon@1.0.0:\n"
        "    dependencies:\n"
        "      prebuild-install: 7.1.2\n",
        encoding="utf-8",
    )
    with pytest.raises(NodeNativeAddonError, match="custom-addon"):
        ensure_no_node_native_addons(
            [{"dependencies": {"custom-addon": "^1.0.0"}}],
            lock_path=pnpm_lock,
            lock_manager="pnpm",
            source=tmp_path,
        )

    yarn_lock = tmp_path / "yarn.lock"
    yarn_lock.write_text(
        '"wrapper@^1.0.0":\n'
        '  version "1.0.0"\n'
        '  dependencies:\n'
        '    sqlite3 "^5.1.7"\n\n'
        '"sqlite3@^5.1.7":\n'
        '  version "5.1.7"\n',
        encoding="utf-8",
    )
    with pytest.raises(NodeNativeAddonError, match="sqlite3"):
        ensure_no_node_native_addons(
            [{"dependencies": {"wrapper": "^1.0.0"}}],
            lock_path=yarn_lock,
            lock_manager="yarn",
            source=tmp_path,
        )


def test_node_native_addon_scopes_pnpm_and_yarn_to_launched_runtime_deps(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_node_process

    # 1. pnpm workspace: agents/a uses ms, sibling apps/web uses better-sqlite3 11.7.0.
    pnpm_ws = tmp_path / "pnpm_ws"
    (pnpm_ws / "agents" / "a").mkdir(parents=True)
    (pnpm_ws / "apps" / "web").mkdir(parents=True)
    (pnpm_ws / "pnpm-workspace.yaml").write_text(
        "packages:\n  - agents/*\n  - apps/*\n", encoding="utf-8"
    )
    (pnpm_ws / "package.json").write_text(
        json.dumps({"name": "ws-root", "private": True}), encoding="utf-8"
    )
    (pnpm_ws / "agents" / "a" / "package.json").write_text(
        json.dumps({"name": "agent-a", "dependencies": {"ms": "^2.1.3"}}),
        encoding="utf-8",
    )
    (pnpm_ws / "agents" / "a" / "index.js").write_text("console.log(1);\n")
    (pnpm_ws / "apps" / "web" / "package.json").write_text(
        json.dumps({"name": "web", "dependencies": {"better-sqlite3": "11.7.0"}}),
        encoding="utf-8",
    )
    (pnpm_ws / "pnpm-lock.yaml").write_text(
        "lockfileVersion: '9.0'\n"
        "importers:\n"
        "  .: {}\n"
        "  agents/a:\n"
        "    dependencies:\n"
        "      ms:\n"
        "        specifier: ^2.1.3\n"
        "        version: 2.1.3\n"
        "  apps/web:\n"
        "    dependencies:\n"
        "      better-sqlite3:\n"
        "        specifier: 11.7.0\n"
        "        version: 11.7.0\n"
        "packages:\n"
        "  ms@2.1.3: {}\n"
        "  better-sqlite3@11.7.0:\n"
        "    requiresBuild: true\n"
        "snapshots:\n"
        "  ms@2.1.3: {}\n"
        "  better-sqlite3@11.7.0: {}\n",
        encoding="utf-8",
    )
    _plan_node_process(
        pnpm_ws,
        name="agent",
        root=pnpm_ws / "agents" / "a",
        run_override=["node", "index.js"],
        control=True,
        needs_secrets=False,
    )

    # 2. pnpm single package: devDependency @vscode/vsce pulls optional keytar.
    pnpm_dev = tmp_path / "pnpm_dev"
    pnpm_dev.mkdir()
    (pnpm_dev / "index.js").write_text("console.log(1);\n")
    (pnpm_dev / "package.json").write_text(
        json.dumps(
            {
                "name": "dev-tool-pkg",
                "dependencies": {"ms": "^2.1.3"},
                "devDependencies": {"@vscode/vsce": "^3.0.0"},
            }
        ),
        encoding="utf-8",
    )
    (pnpm_dev / "pnpm-lock.yaml").write_text(
        "lockfileVersion: '9.0'\n"
        "importers:\n"
        "  .:\n"
        "    dependencies:\n"
        "      ms:\n"
        "        specifier: ^2.1.3\n"
        "        version: 2.1.3\n"
        "    devDependencies:\n"
        "      '@vscode/vsce':\n"
        "        specifier: ^3.0.0\n"
        "        version: 3.0.0\n"
        "packages:\n"
        "  ms@2.1.3: {}\n"
        "  '@vscode/vsce@3.0.0': {}\n"
        "  keytar@7.9.0:\n"
        "    requiresBuild: true\n"
        "snapshots:\n"
        "  ms@2.1.3: {}\n"
        "  '@vscode/vsce@3.0.0':\n"
        "    optionalDependencies:\n"
        "      keytar: 7.9.0\n"
        "  keytar@7.9.0: {}\n",
        encoding="utf-8",
    )
    _plan_node_process(
        pnpm_dev,
        name="agent",
        root=pnpm_dev,
        run_override=["node", "index.js"],
        control=True,
        needs_secrets=False,
    )

    # 3. yarn workspace: agents/a uses ms, sibling apps/web uses better-sqlite3 11.7.0.
    yarn_ws = tmp_path / "yarn_ws"
    (yarn_ws / "agents" / "a").mkdir(parents=True)
    (yarn_ws / "apps" / "web").mkdir(parents=True)
    (yarn_ws / "package.json").write_text(
        json.dumps({"name": "ws-root", "private": True, "workspaces": ["agents/*", "apps/*"]}),
        encoding="utf-8",
    )
    (yarn_ws / "agents" / "a" / "package.json").write_text(
        json.dumps({"name": "agent-a", "dependencies": {"ms": "^2.1.3"}}),
        encoding="utf-8",
    )
    (yarn_ws / "agents" / "a" / "index.js").write_text("console.log(1);\n")
    (yarn_ws / "apps" / "web" / "package.json").write_text(
        json.dumps({"name": "web", "dependencies": {"better-sqlite3": "11.7.0"}}),
        encoding="utf-8",
    )
    (yarn_ws / "yarn.lock").write_text(
        '"ms@^2.1.3":\n'
        '  version "2.1.3"\n\n'
        '"better-sqlite3@11.7.0":\n'
        '  version "11.7.0"\n',
        encoding="utf-8",
    )
    _plan_node_process(
        yarn_ws,
        name="agent",
        root=yarn_ws / "agents" / "a",
        run_override=["node", "index.js"],
        control=True,
        needs_secrets=False,
    )

    # 4. yarn single package: devDependency @vscode/vsce pulls optional keytar.
    yarn_dev = tmp_path / "yarn_dev"
    yarn_dev.mkdir()
    (yarn_dev / "index.js").write_text("console.log(1);\n")
    (yarn_dev / "package.json").write_text(
        json.dumps(
            {
                "name": "yarn-dev-tool",
                "dependencies": {"ms": "^2.1.3"},
                "devDependencies": {"@vscode/vsce": "^3.0.0"},
            }
        ),
        encoding="utf-8",
    )
    (yarn_dev / "yarn.lock").write_text(
        '"ms@^2.1.3":\n'
        '  version "2.1.3"\n\n'
        '"@vscode/vsce@^3.0.0":\n'
        '  version "3.0.0"\n'
        '  optionalDependencies:\n'
        '    keytar "^7.9.0"\n\n'
        '"keytar@^7.9.0":\n'
        '  version "7.9.0"\n',
        encoding="utf-8",
    )
    _plan_node_process(
        yarn_dev,
        name="agent",
        root=yarn_dev,
        run_override=["node", "index.js"],
        control=True,
        needs_secrets=False,
    )


def test_node_plan_yarn_berry_refuses_native_addons_and_respects_optional_meta_and_workspaces(
    tmp_path: Path,
) -> None:
    """Yarn 2+ lockfiles parse @npm: headers, skip dependenciesMeta optional deps, and scope workspaces."""
    from fi.alk.harness.bundle_author_v2 import BundleAuthorError, _plan_node_process

    # 1. Yarn 4 lockfile with old bcrypt / better-sqlite3 / isolated-vm / transitive checkpoint is refused.
    for case_name, deps, lock_body, expected_pkg in [
        (
            "bcrypt-old",
            {"bcrypt": "5.1.1"},
            '__metadata:\n  version: 8\n\n'
            '"bcrypt@npm:5.1.1":\n'
            '  version: 5.1.1\n'
            '  resolution: "bcrypt@npm:5.1.1"\n',
            "bcrypt",
        ),
        (
            "better-sqlite3-11",
            {"better-sqlite3": "^11.10.0"},
            '__metadata:\n  version: 8\n\n'
            '"better-sqlite3@npm:^11.10.0":\n'
            '  version: 11.10.0\n'
            '  resolution: "better-sqlite3@npm:11.10.0"\n',
            "better-sqlite3",
        ),
        (
            "isolated-vm-old",
            {"isolated-vm": "6.1.0"},
            '__metadata:\n  version: 8\n\n'
            '"isolated-vm@npm:6.1.0":\n'
            '  version: 6.1.0\n'
            '  resolution: "isolated-vm@npm:6.1.0"\n',
            "isolated-vm",
        ),
        (
            "transitive-checkpoint",
            {"@langchain/langgraph-checkpoint-sqlite": "^0.1.5"},
            '__metadata:\n  version: 8\n\n'
            '"@langchain/langgraph-checkpoint-sqlite@npm:^0.1.5":\n'
            '  version: 0.1.5\n'
            '  resolution: "@langchain/langgraph-checkpoint-sqlite@npm:0.1.5"\n'
            '  dependencies:\n'
            '    better-sqlite3: "npm:^11.10.0"\n\n'
            '"better-sqlite3@npm:^11.10.0":\n'
            '  version: 11.10.0\n'
            '  resolution: "better-sqlite3@npm:11.10.0"\n',
            "better-sqlite3",
        ),
    ]:
        proj = tmp_path / f"yarn4_{case_name}"
        proj.mkdir()
        (proj / "index.js").write_text("console.log(1);\n", encoding="utf-8")
        (proj / "package.json").write_text(
            json.dumps(
                {
                    "name": case_name,
                    "packageManager": "yarn@4.5.3",
                    "dependencies": deps,
                }
            ),
            encoding="utf-8",
        )
        (proj / "yarn.lock").write_text(lock_body, encoding="utf-8")
        with pytest.raises(BundleAuthorError, match="runtime_node_native_addon_unsupported") as exc:
            _plan_node_process(
                proj,
                name="agent",
                root=proj,
                run_override=["node", "index.js"],
                control=True,
                needs_secrets=False,
            )
        assert expected_pkg in str(exc.value)

    # 2. Yarn 4 runtime dep on @vscode/vsce 3.2.1 with keytar marked optional in dependenciesMeta plans cleanly.
    vsce_proj = tmp_path / "yarn4_vsce_optional_meta"
    vsce_proj.mkdir()
    (vsce_proj / "index.js").write_text("console.log(1);\n", encoding="utf-8")
    (vsce_proj / "package.json").write_text(
        json.dumps(
            {
                "name": "vsce-agent",
                "packageManager": "yarn@4.5.3",
                "dependencies": {"@vscode/vsce": "^3.2.1"},
            }
        ),
        encoding="utf-8",
    )
    (vsce_proj / "yarn.lock").write_text(
        '__metadata:\n'
        '  version: 8\n\n'
        '"@vscode/vsce@npm:^3.2.1":\n'
        '  version: 3.2.1\n'
        '  resolution: "@vscode/vsce@npm:3.2.1"\n'
        '  dependencies:\n'
        '    keytar: "npm:^7.9.0"\n'
        '    ms: "npm:^2.1.3"\n'
        '  dependenciesMeta:\n'
        '    keytar:\n'
        '      optional: true\n\n'
        '"keytar@npm:^7.9.0":\n'
        '  version: 7.9.0\n'
        '  resolution: "keytar@npm:7.9.0"\n\n'
        '"ms@npm:^2.1.3":\n'
        '  version: 2.1.3\n'
        '  resolution: "ms@npm:2.1.3"\n',
        encoding="utf-8",
    )
    _plan_node_process(
        vsce_proj,
        name="agent",
        root=vsce_proj,
        run_override=["node", "index.js"],
        control=True,
        needs_secrets=False,
    )

    # 3. Yarn 4 workspace: sibling lib has sqlite3 ONLY in devDependencies (included in its yarn.lock entry) -> plans cleanly.
    y4_ws = tmp_path / "yarn4_ws_sibling_devdep"
    (y4_ws / "packages" / "agent").mkdir(parents=True)
    (y4_ws / "packages" / "lib").mkdir(parents=True)
    (y4_ws / "package.json").write_text(
        json.dumps(
            {
                "name": "mono",
                "private": True,
                "packageManager": "yarn@4.5.3",
                "workspaces": ["packages/*"],
            }
        ),
        encoding="utf-8",
    )
    (y4_ws / "packages" / "agent" / "package.json").write_text(
        json.dumps(
            {
                "name": "@mono/agent",
                "dependencies": {"@mono/lib": "workspace:^"},
            }
        ),
        encoding="utf-8",
    )
    (y4_ws / "packages" / "agent" / "index.js").write_text("console.log(1);\n", encoding="utf-8")
    (y4_ws / "packages" / "lib" / "package.json").write_text(
        json.dumps(
            {
                "name": "@mono/lib",
                "dependencies": {"ms": "^2.1.3"},
                "devDependencies": {"sqlite3": "^5.1.7"},
            }
        ),
        encoding="utf-8",
    )
    (y4_ws / "yarn.lock").write_text(
        '__metadata:\n'
        '  version: 8\n\n'
        '"@mono/agent@workspace:packages/agent":\n'
        '  version: 0.0.0-use.local\n'
        '  resolution: "@mono/agent@workspace:packages/agent"\n'
        '  dependencies:\n'
        '    "@mono/lib": "workspace:^"\n\n'
        '"@mono/lib@workspace:packages/lib":\n'
        '  version: 0.0.0-use.local\n'
        '  resolution: "@mono/lib@workspace:packages/lib"\n'
        '  dependencies:\n'
        '    ms: "npm:^2.1.3"\n'
        '    sqlite3: "npm:^5.1.7"\n\n'
        '"ms@npm:^2.1.3":\n'
        '  version: 2.1.3\n'
        '  resolution: "ms@npm:2.1.3"\n\n'
        '"sqlite3@npm:^5.1.7":\n'
        '  version: 5.1.7\n'
        '  resolution: "sqlite3@npm:5.1.7"\n',
        encoding="utf-8",
    )
    _plan_node_process(
        y4_ws,
        name="agent",
        root=y4_ws / "packages" / "agent",
        run_override=["node", "index.js"],
        control=True,
        needs_secrets=False,
    )

    # 4. Yarn 1 workspace: sibling lib with runtime sqlite3 dependency is refused via sibling package.json.
    y1_ws = tmp_path / "yarn1_ws_sibling_runtime"
    (y1_ws / "packages" / "agent").mkdir(parents=True)
    (y1_ws / "packages" / "lib").mkdir(parents=True)
    (y1_ws / "package.json").write_text(
        json.dumps({"name": "mono-v1", "private": True, "workspaces": ["packages/*"]}),
        encoding="utf-8",
    )
    (y1_ws / "packages" / "agent" / "package.json").write_text(
        json.dumps({"name": "@mono/agent", "dependencies": {"@mono/lib": "1.0.0"}}),
        encoding="utf-8",
    )
    (y1_ws / "packages" / "agent" / "index.js").write_text("console.log(1);\n", encoding="utf-8")
    (y1_ws / "packages" / "lib" / "package.json").write_text(
        json.dumps({"name": "@mono/lib", "version": "1.0.0", "dependencies": {"sqlite3": "^5.1.7"}}),
        encoding="utf-8",
    )
    (y1_ws / "yarn.lock").write_text(
        '"sqlite3@^5.1.7":\n  version "5.1.7"\n',
        encoding="utf-8",
    )
    with pytest.raises(BundleAuthorError, match="runtime_node_native_addon_unsupported") as exc:
        _plan_node_process(
            y1_ws,
            name="agent",
            root=y1_ws / "packages" / "agent",
            run_override=["node", "index.js"],
            control=True,
            needs_secrets=False,
        )
    assert "sqlite3" in str(exc.value)

    # 5. npm: alias ("db": "npm:sqlite3@5.1.7") is refused under Yarn 4 and Yarn 1.
    alias_proj = tmp_path / "yarn4_npm_alias"
    alias_proj.mkdir()
    (alias_proj / "index.js").write_text("console.log(1);\n", encoding="utf-8")
    (alias_proj / "package.json").write_text(
        json.dumps(
            {
                "name": "alias-agent",
                "packageManager": "yarn@4.5.3",
                "dependencies": {"db": "npm:sqlite3@5.1.7"},
            }
        ),
        encoding="utf-8",
    )
    (alias_proj / "yarn.lock").write_text(
        '__metadata:\n  version: 8\n\n'
        '"db@npm:sqlite3@5.1.7":\n'
        '  version: 5.1.7\n'
        '  resolution: "sqlite3@npm:5.1.7"\n',
        encoding="utf-8",
    )
    with pytest.raises(BundleAuthorError, match="runtime_node_native_addon_unsupported") as exc:
        _plan_node_process(
            alias_proj,
            name="agent",
            root=alias_proj,
            run_override=["node", "index.js"],
            control=True,
            needs_secrets=False,
        )
    assert "sqlite3" in str(exc.value)


def test_working_npm_aliases_and_yarn_resolutions_are_not_refused(tmp_path):
    """Working aliases to safe packages must be checked by resolved target, not alias name."""
    from fi.alk.harness.bundle_author_v2 import _plan_node_process
    from fi.alk.harness.node_native_addons import detect_node_native_addons

    # 1. Yarn 1 aliases: bcrypt -> bcryptjs, bcrypt -> @node-rs/bcrypt, canvas -> @napi-rs/canvas, node-sass -> sass
    y1 = tmp_path / "yarn1_safe_aliases"
    y1.mkdir()
    (y1 / "index.js").write_text("console.log(1);\n", encoding="utf-8")
    (y1 / "package.json").write_text(
        json.dumps(
            {
                "name": "y1-aliases",
                "dependencies": {
                    "bcrypt": "npm:bcryptjs@2.4.3",
                    "hasher": "npm:@node-rs/bcrypt@1.10.7",
                    "canvas": "npm:@napi-rs/canvas@0.1.65",
                    "node-sass": "npm:sass@1.77.8",
                },
            }
        ),
        encoding="utf-8",
    )
    (y1 / "yarn.lock").write_text(
        '"bcrypt@npm:bcryptjs@2.4.3":\n  version "2.4.3"\n\n'
        '"hasher@npm:@node-rs/bcrypt@1.10.7":\n  version "1.10.7"\n\n'
        '"canvas@npm:@napi-rs/canvas@0.1.65":\n  version "0.1.65"\n\n'
        '"node-sass@npm:sass@1.77.8":\n  version "1.77.8"\n',
        encoding="utf-8",
    )
    _plan_node_process(
        y1,
        name="agent",
        root=y1,
        run_override=["node", "index.js"],
        control=True,
        needs_secrets=False,
    )

    # 2. Yarn 4 alias + resolutions override ("bcrypt": "npm:bcryptjs@2.4.3")
    y4 = tmp_path / "yarn4_resolutions_safe"
    y4.mkdir()
    (y4 / "index.js").write_text("console.log(1);\n", encoding="utf-8")
    (y4 / "package.json").write_text(
        json.dumps(
            {
                "name": "y4-resolutions",
                "packageManager": "yarn@4.5.3",
                "dependencies": {
                    "bcrypt": "^5.1.1",
                    "canvas": "npm:@napi-rs/canvas@0.1.65",
                    "node-sass": "npm:sass@1.77.8",
                },
                "resolutions": {"bcrypt": "npm:bcryptjs@2.4.3"},
            }
        ),
        encoding="utf-8",
    )
    (y4 / "yarn.lock").write_text(
        '__metadata:\n  version: 8\n\n'
        '"bcrypt@npm:^5.1.1":\n'
        '  version: 2.4.3\n'
        '  resolution: "bcryptjs@npm:2.4.3"\n\n'
        '"canvas@npm:@napi-rs/canvas@0.1.65":\n'
        '  version: 0.1.65\n'
        '  resolution: "@napi-rs/canvas@npm:0.1.65"\n\n'
        '"node-sass@npm:sass@1.77.8":\n'
        '  version: 1.77.8\n'
        '  resolution: "sass@npm:1.77.8"\n',
        encoding="utf-8",
    )
    _plan_node_process(
        y4,
        name="agent",
        root=y4,
        run_override=["node", "index.js"],
        control=True,
        needs_secrets=False,
    )

    # 3. npm + pnpm aliases for KNOWN_NATIVE_ADDON_PACKAGES (canvas, node-sass) are not refused.
    npm_proj = tmp_path / "npm_safe_aliases"
    npm_proj.mkdir()
    npm_manifest = {
        "name": "npm-safe-aliases",
        "dependencies": {
            "canvas": "npm:@napi-rs/canvas@0.1.65",
            "node-sass": "npm:sass@1.77.8",
        },
    }
    npm_lock = npm_proj / "package-lock.json"
    npm_lock.write_text(
        json.dumps(
            {
                "lockfileVersion": 3,
                "packages": {
                    "": npm_manifest,
                    "node_modules/canvas": {
                        "name": "@napi-rs/canvas",
                        "version": "0.1.65",
                    },
                    "node_modules/node-sass": {
                        "name": "sass",
                        "version": "1.77.8",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    assert (
        detect_node_native_addons(
            [npm_manifest], lock_path=npm_lock, lock_manager="npm", source=npm_proj
        )
        == []
    )

    pnpm_lock = npm_proj / "pnpm-lock.yaml"
    pnpm_lock.write_text(
        "lockfileVersion: '9.0'\n"
        "importers:\n"
        "  .:\n"
        "    dependencies:\n"
        "      canvas:\n"
        "        specifier: npm:@napi-rs/canvas@0.1.65\n"
        "        version: '@napi-rs/canvas@0.1.65'\n"
        "      node-sass:\n"
        "        specifier: npm:sass@1.77.8\n"
        "        version: sass@1.77.8\n"
        "packages:\n"
        "  '@napi-rs/canvas@0.1.65': {}\n"
        "  sass@1.77.8: {}\n",
        encoding="utf-8",
    )
    assert (
        detect_node_native_addons(
            [npm_manifest], lock_path=pnpm_lock, lock_manager="pnpm", source=npm_proj
        )
        == []
    )


def test_yarn_workspaces_outside_root_and_leading_slash_do_not_crash(tmp_path):
    """Workspaces pointing to ../shared/* or /packages/* must not raise ValueError/NotImplementedError."""
    from fi.alk.harness.bundle_author_v2 import _plan_node_process
    (tmp_path / "shared" / "util").mkdir(parents=True)
    (tmp_path / "shared" / "util" / "package.json").write_text(
        json.dumps({"name": "@acme/shared", "version": "1.0.0"}),
        encoding="utf-8",
    )
    app = tmp_path / "app"
    (app / "packages" / "a").mkdir(parents=True)
    (app / "package.json").write_text(
        json.dumps(
            {
                "name": "app-root",
                "private": True,
                "workspaces": ["packages/*", "../shared/*", "/packages/*"],
            }
        ),
        encoding="utf-8",
    )
    (app / "packages" / "a" / "package.json").write_text(
        json.dumps({"name": "@acme/a", "dependencies": {"ms": "^2.1.3"}}),
        encoding="utf-8",
    )
    (app / "packages" / "a" / "index.js").write_text("console.log(1);\n", encoding="utf-8")
    (app / "yarn.lock").write_text('"ms@^2.1.3":\n  version "2.1.3"\n', encoding="utf-8")
    _plan_node_process(
        tmp_path,
        name="agent",
        root=app / "packages" / "a",
        run_override=["node", "index.js"],
        control=True,
        needs_secrets=False,
    )


def test_crafted_and_malformed_lockfiles_do_not_stall_or_crash(tmp_path):
    """Adversarial or malformed lockfiles must complete quickly without unhandled exceptions."""
    import time

    from fi.alk.harness.node_native_addons import detect_node_native_addons

    # 1. Yarn dependency/resolution lines with 78 KB of spaces do not backtrack quadratically.
    spaces = " " * 78_000
    yarn_spaces = tmp_path / "yarn_spaces.lock"
    yarn_spaces.write_text(
        '__metadata:\n  version: 8\n\n'
        '"a@npm:1.0.0":\n'
        '  version: 1.0.0\n'
        f'  resolution:{spaces}"   a@npm:1.0.0"\n'
        '  dependencies:\n'
        f'    dep:{spaces}"   ^1.0.0"\n'
        f'    dep2{spaces}"   ^1.0.0"\n',
        encoding="utf-8",
    )
    t0 = time.monotonic()
    assert (
        detect_node_native_addons(
            [{"dependencies": {"a": "1.0.0"}}],
            lock_path=yarn_spaces,
            lock_manager="yarn",
            source=tmp_path,
        )
        == []
    )
    assert time.monotonic() - t0 < 1.0

    # 2. Yarn 1 chain of 600 sibling workspaces does not hit RecursionError.
    ws_chain = tmp_path / "ws_chain"
    ws_chain.mkdir()
    ws_manifest = {"name": "chain-root", "private": True, "workspaces": ["pkgs/*"]}
    (ws_chain / "package.json").write_text(json.dumps(ws_manifest), encoding="utf-8")
    for idx in range(600):
        pkg_dir = ws_chain / "pkgs" / f"p{idx}"
        pkg_dir.mkdir(parents=True)
        deps = {f"p{idx + 1}": "1.0.0"} if idx + 1 < 600 else {"sqlite3": "^5.1.7"}
        (pkg_dir / "package.json").write_text(
            json.dumps({"name": f"p{idx}", "version": "1.0.0", "dependencies": deps}),
            encoding="utf-8",
        )
    chain_lock = ws_chain / "yarn.lock"
    chain_lock.write_text('"sqlite3@^5.1.7":\n  version "5.1.7"\n', encoding="utf-8")
    assert detect_node_native_addons(
        [ws_manifest, {"dependencies": {"p0": "1.0.0"}}],
        lock_path=chain_lock,
        lock_manager="yarn",
        source=ws_chain,
    ) == ["sqlite3"]

    # 3. 16,000 yarn blocks for one package with non-matching ranges do not go quadratic.
    many_blocks_lock = tmp_path / "yarn_many_blocks.lock"
    block_lines = [
        f'"pkg@npm:{i}.0.0":\n  version: {i}.0.0\n  dependencies:\n    pkg: "npm:^999999.0.0"\n'
        for i in range(16_000)
    ]
    many_blocks_lock.write_text("\n".join(block_lines), encoding="utf-8")
    t1 = time.monotonic()
    assert (
        detect_node_native_addons(
            [{"dependencies": {"pkg": "^999999.0.0"}}],
            lock_path=many_blocks_lock,
            lock_manager="yarn",
            source=tmp_path,
        )
        == []
    )
    assert time.monotonic() - t1 < 2.0

    # 4. Very long npm link target path completes quickly.
    long_target = "/".join(["a"] * 5000)
    npm_long = tmp_path / "npm_long_link.json"
    npm_long.write_text(
        json.dumps(
            {
                "lockfileVersion": 3,
                "packages": {
                    "": {"dependencies": {"linked": "1.0.0"}},
                    "node_modules/linked": {"link": True, "resolved": long_target},
                    long_target: {
                        "name": "linked",
                        "version": "1.0.0",
                        "dependencies": {f"d{i}": "1.0.0" for i in range(200)},
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    t2 = time.monotonic()
    assert (
        detect_node_native_addons(
            [{"dependencies": {"linked": "1.0.0"}}],
            lock_path=npm_long,
            lock_manager="npm",
            source=tmp_path,
        )
        == []
    )
    assert time.monotonic() - t2 < 1.0

    # 5. Non-UTF-8, deeply nested JSON/YAML, and invalid YAML date fail safely as unreadable.
    bad_utf8 = tmp_path / "bad_utf8.lock"
    bad_utf8.write_bytes(b"\xff\xfe\xfd")
    assert (
        detect_node_native_addons(
            [{"dependencies": {"ms": "^2.0.0"}}],
            lock_path=bad_utf8,
            lock_manager="yarn",
            source=tmp_path,
        )
        == []
    )

    deep_json = tmp_path / "deep.json"
    deep_json.write_text('{"a":' * 2000 + "1" + "}" * 2000, encoding="utf-8")
    assert (
        detect_node_native_addons(
            [{"dependencies": {"ms": "^2.0.0"}}],
            lock_path=deep_json,
            lock_manager="npm",
            source=tmp_path,
        )
        == []
    )

    deep_yaml = tmp_path / "deep.yaml"
    deep_yaml.write_text("[" * 2000 + "]" * 2000, encoding="utf-8")
    assert (
        detect_node_native_addons(
            [{"dependencies": {"ms": "^2.0.0"}}],
            lock_path=deep_yaml,
            lock_manager="pnpm",
            source=tmp_path,
        )
        == []
    )

    bad_date_yaml = tmp_path / "bad_date.yaml"
    bad_date_yaml.write_text("lockfileVersion: 9999-99-99\n", encoding="utf-8")
    assert (
        detect_node_native_addons(
            [{"dependencies": {"ms": "^2.0.0"}}],
            lock_path=bad_date_yaml,
            lock_manager="pnpm",
            source=tmp_path,
        )
        == []
    )

    # 6. Multi-document pnpm lockfile is still scanned.
    multi_pnpm = tmp_path / "multi-pnpm-lock.yaml"
    multi_pnpm.write_text(
        "lockfileVersion: '9.0'\n"
        "importers:\n"
        "  .:\n"
        "    dependencies:\n"
        "      sqlite3:\n"
        "        specifier: ^5.1.7\n"
        "        version: 5.1.7\n"
        "packages:\n"
        "  sqlite3@5.1.7: {}\n"
        "---\n"
        "settings:\n"
        "  autoInstallPeers: true\n",
        encoding="utf-8",
    )
    assert detect_node_native_addons(
        [{"dependencies": {"sqlite3": "^5.1.7"}}],
        lock_path=multi_pnpm,
        lock_manager="pnpm",
        source=tmp_path,
    ) == ["sqlite3"]


def test_filter_harness_diagnostic_redactions_allows_plain_model_ids_and_blocks_bypasses():
    from fi._diagnostics import filter_diagnostic_redaction_values
    from fi.alk.harness.process_diagnostics import filter_harness_diagnostic_redactions

    assert filter_harness_diagnostic_redactions(None, target_only=True) is None
    with pytest.raises(ValueError, match="requires purposes or target_only=True"):
        filter_diagnostic_redaction_values({"DEFAULT_MODEL": "claude-3-opus-20240229"})

    allowed_models = {
        "DEFAULT_MODEL": "claude-3-opus-20240229",
        "OPENAI_MODEL": "gpt-4o-mini-2024-07-18",
        "ANTHROPIC_MODEL_ID": "anthropic/claude-3-5-sonnet-20241022",
        "LLM_MODEL": "vertex_ai/gemini-3.7-flash",
        "MODEL": "us.anthropic.claude-3-5-sonnet-20241022-v2:0",
    }
    purposes = {k: "target_provider" for k in allowed_models}
    assert filter_harness_diagnostic_redactions(allowed_models, purposes=purposes) == {}

    # All bypasses & sensitive entries MUST stay redacted.
    must_keep = {
        "SIM_MODEL": "claude-3-opus-20240229",  # simulator_provider purpose
        "MISSING_PURPOSE_MODEL": "gpt-4o-mini",  # absent from purposes
        "ALK_HARNESS_MODEL": "gemini-3.7-flash",  # platform-reserved prefix
        "ANTHROPIC_BASE_URL": "https://api.anthropic.com",
        "ENDPOINT": "https://api.example.com",
        "HOST": "api.example.com",
        "CUSTOM_ENDPOINT_TAG": "prod-us-east",
        "ANTHROPIC_API_KEY": "sk-ant-fake1234567890abcdef",
        "TINY_SECRET": "Q",
        "AUTH_MODEL": "gpt-4o",
        "KEY_MODEL": "gpt-4o",
        "SECRET_MODEL": "gpt-4o",
        "SPACE_MODEL": "claude-3-opus-20240229 ",  # trailing whitespace
        "URL_MODEL": "https://api.example.com/v1/models/gpt-4o",
        "CREDS_MODEL": "user:pass@host:5432",
        "SK_MODEL": "sk-ant-fake1234567890",
        "UUID_MODEL": "550e8400-e29b-41d4-a716-446655440000",
        "LONG_TOKEN_MODEL": "AbCdEfGhIjKlMnOpQrSt",
        "LONG_HEX_MODEL": "0123456789abcdef0123",
    }
    must_keep_purposes = {
        k: ("simulator_provider" if k == "SIM_MODEL" else "target_provider")
        for k in must_keep
        if k != "MISSING_PURPOSE_MODEL"
    }
    filtered = filter_harness_diagnostic_redactions(
        must_keep, purposes=must_keep_purposes
    )
    assert filtered == must_keep


def test_env_file_default_model_unquoted_quoted_and_commented_stays_readable(tmp_path):
    clean_env = (
        "DEFAULT_MODEL=claude-3-opus-20240229\n"
        'ALT_MODEL="claude-3-5-sonnet-20241022"\n'
        "SINGLE_MODEL='gpt-4o-mini-2024-07-18'\n"
        "COMMENTED_MODEL=vertex_ai/gemini-2.0-flash-001 # prod\n"
        'QUOTED_COMMENT_MODEL="claude-sonnet-4-20250514" # prod\n'
        "ANTHROPIC_API_KEY=sk-ant-fake1234567890abcdef\n"
    )
    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    source = _source(clean_dir, {".env": clean_env})
    log = (
        "Configured DSPy with models: claude-3-opus-20240229 "
        "claude-3-5-sonnet-20241022 gpt-4o-mini-2024-07-18 "
        "vertex_ai/gemini-2.0-flash-001 claude-sonnet-4-20250514\n"
        "Error with key sk-ant-fake1234567890abcdef\n"
    )
    text = _evidence(clean_dir, source, log)
    for model_id in (
        "claude-3-opus-20240229",
        "claude-3-5-sonnet-20241022",
        "gpt-4o-mini-2024-07-18",
        "vertex_ai/gemini-2.0-flash-001",
        "claude-sonnet-4-20250514",
    ):
        assert model_id in text
    assert "sk-ant-fake1234567890abcdef" not in text
    assert "<redacted>" in text

    # AUTH_MODEL in .env MUST still be masked!
    auth_dir = tmp_path / "auth"
    auth_dir.mkdir()
    auth_src = _source(auth_dir, {".env": 'AUTH_MODEL="claude-3-opus-20240229"\n'})
    auth_text = _evidence(auth_dir, auth_src, "model claude-3-opus-20240229\n")
    assert "claude-3-opus-20240229" not in auth_text


def test_call_runner_fatal_error_preserves_target_default_model_before_target_prefixing(
    tmp_path,
):
    from fi.alk.harness import user_files
    from fi.alk.harness.call_runner import _extract_call_fatal_agent_error
    from fi.alk.harness.process_diagnostics import filter_harness_diagnostic_redactions
    from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeState

    log_path = tmp_path / "agent.log"
    log_path.write_text("", encoding="utf-8")
    mark = user_files.mark_file(log_path)
    log_path.write_text(
        "ERROR livekit.agents: AgentSession is closing due to unrecoverable error: "
        'litellm.NotFoundError: [anthropic/claude-3-opus-20240229] model "claude-3-opus-20240229" not found '
        "(key=sk-ant-secret1234567890, sim=sim-secret-model-token)\n",
        encoding="utf-8",
    )
    runtime = EnvironmentRuntime(
        runtime_id="rt-0",
        bundle_digest="sha256:test",
        world_index=0,
        state=RuntimeState.READY,
        endpoints={},
    )
    runtime._agent_log_path = log_path

    target_secrets = {
        "DEFAULT_MODEL": "claude-3-opus-20240229",
        "ANTHROPIC_API_KEY": "sk-ant-secret1234567890",
    }
    sim_secrets = {"ALK_HARNESS_MODEL": "sim-secret-model-token"}
    filtered_target = (
        filter_harness_diagnostic_redactions(target_secrets, target_only=True) or {}
    )
    secret_values = {
        **{f"target:{k}": v for k, v in filtered_target.items()},
        **{f"simulator:{k}": v for k, v in sim_secrets.items()},
    }
    err = _extract_call_fatal_agent_error(
        runtime, mark, work_directory=tmp_path, secret_values=secret_values
    )
    assert err is not None
    assert 'model "claude-3-opus-20240229" not found' in err.detail
    assert "sk-ant-secret1234567890" not in err.detail
    assert "sim-secret-model-token" not in err.detail


def test_filter_harness_diagnostic_redactions_preserves_non_secret_target_config_and_blocks_bypasses():
    """Bug #37: non-secret target config (LLM ID/family, local bind host, port, booleans,
    log levels, tuning timeouts) must not shred diagnostic logs, while real secrets, private
    hosts, PINs, simulator vars, and platform-reserved vars stay strictly redacted."""
    from fi._diagnostics import sanitize_diagnostic
    from fi.alk.harness.process_diagnostics import filter_harness_diagnostic_redactions

    target_env = {
        "OPENAI_API_KEY": "sk-proj-supersecretkey123456",
        "DEFAULT_LLM": "gpt-4o-mini",
        "DEFAULT_LLM_FAMILY": "unknown",
        "SERVER_HOST": "0.0.0.0",
        "BIND_HOST": "127.0.0.1",
        "LOCAL_HOST": "localhost",
        "SERVER_PORT": "11435",
        "DEBUG": "false",
        "AUTO_RELOAD": "0",
        "HEADLESS": "1",
        "LOG_LEVEL": "info",
        "BACKEND_REQUEST_TIMEOUT": "60",
        "MAX_TURNS": "20",
        "TEMPERATURE": "0.2",
    }
    purposes = {k: "target_provider" for k in target_env}
    filtered = filter_harness_diagnostic_redactions(target_env, purposes=purposes)
    assert filtered == {"OPENAI_API_KEY": "sk-proj-supersecretkey123456"}

    # Replicate i04387ldkszvspnp4gmaf Uvicorn + world_actors diagnostics:
    sample_log = (
        "INFO: default_llm: gpt-4o-mini\n"
        "INFO: default_llm_family: unknown\n"
        "INFO: server_host: 0.0.0.0\n"
        "INFO: server_port: 11435\n"
        "INFO: Uvicorn running on http://0.0.0.0:11435 (Press CTRL+C to quit)\n"
        '{"door": "unknown", "no_change": "unknown", '
        '"note": "so what they changed is unknown.", '
        '"leak": "sk-proj-supersecretkey123456"}\n'
    )
    cleaned = sanitize_diagnostic(sample_log, filtered)
    assert "sk-proj-supersecretkey123456" not in cleaned
    assert "http://0.0.0.0:11435" in cleaned
    assert "default_llm: gpt-4o-mini" in cleaned
    assert "default_llm_family: unknown" in cleaned
    assert '"door": "unknown"' in cleaned
    assert '"no_change": "unknown"' in cleaned
    assert "so what they changed is unknown." in cleaned

    # Adversarial bypasses MUST all stay strictly redacted.
    must_keep = {
        "BANK_PIN": "12345",
        "VERIFY_OTP": "84729",
        "HOST": "api.example.com",
        "SERVER_HOST": "10.0.1.5",
        "SERVER_PORT": "99999",
        "ZERO_PORT": "0",
        "SECRET_PORT": "8000",
        "AUTH_LLM": "gpt-4o",
        "SIM_PORT": "8000",
        "SIMULATOR_PORT": "8000",
        "ALK_PORT": "8000",
        "TOKEN_DEBUG": "1",
        "API_KEY": "true",
        "AUTH_HOST": "localhost",
        "ADMIN_PASSPHRASE": "true",
        "MAX_TOKENS": "4096",
        "SOME_ARBITRARY_NUMBER": "11435",
        "UNICODE_PORT": "٨٠٠٠",
        "UNICODE_TIMEOUT": "٦٠",
        "WHITESPACE_PORT": "8000 ",
        "CONTROL_BOOL": "true\x00",
    }
    must_keep_purposes = {
        k: ("simulator_provider" if k == "SIM_PORT" else "target_provider")
        for k in must_keep
    }
    assert (
        filter_harness_diagnostic_redactions(must_keep, purposes=must_keep_purposes)
        == must_keep
    )
