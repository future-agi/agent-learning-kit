"""The build id a reading records comes from the image the kit runs in, never from the checkout
that publishes a template over some other image (TH-10400)."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import seed_contract

ROOT = Path(__file__).resolve().parents[1]
CLEAN = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
def script():
    path = ROOT / "scripts" / "e2b-template.py"
    spec = importlib.util.spec_from_file_location("e2b_template_script", path)
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = loaded
    try:
        spec.loader.exec_module(loaded)
        yield loaded
    finally:
        sys.modules.pop(spec.name, None)


def _recorded(monkeypatch, value: str) -> str:
    monkeypatch.setenv("ALK_BUILD_ID", value)
    return seed_contract._build_id()


def test_the_image_carries_its_own_build_id(monkeypatch):
    lines = (ROOT / "Dockerfile.hosted").read_text().splitlines()
    arg = next(
        i
        for i, line in enumerate(lines)
        if line.startswith("ARG ALK_HOSTED_SOURCE_REVISION=")
    )
    env = lines.index("ENV ALK_BUILD_ID=${ALK_HOSTED_SOURCE_REVISION}")
    assert env > arg
    # An image built without the argument (the Daytona snapshot, a local build) records no build.
    default = lines[arg].split("=", 1)[1]
    assert _recorded(monkeypatch, default) == ""


def test_an_image_built_from_a_dirty_checkout_records_no_build(script, monkeypatch):
    assert script._image_revision(CLEAN, dirty=False) == CLEAN
    dirty = script._image_revision(CLEAN, dirty=True)
    assert dirty.startswith(CLEAN)
    assert _recorded(monkeypatch, dirty) == ""


def test_the_template_stamps_a_build_id_only_for_an_image_this_run_built(script):
    assert "ALK_BUILD_ID" not in script._template_envs(None)
    assert script._template_envs(CLEAN) == {
        **script.HOSTED_RUNTIME_ENV,
        "ALK_BUILD_ID": CLEAN,
    }
    assert "ALK_BUILD_ID" not in script.HOSTED_RUNTIME_ENV


def test_the_template_carries_the_images_handler_isolation(script):
    """The image's ENV may not reach a command, so the template repeats the handler isolation the
    image sets, as it repeats PATH and the rest of that block."""
    image = (ROOT / "Dockerfile.hosted").read_text(encoding="utf-8")
    assert "ALK_HANDLER_ISOLATION=namespace" in image
    for revision in (None, CLEAN):
        assert script._template_envs(revision)["ALK_HANDLER_ISOLATION"] == "namespace"


class _Published(Exception):
    pass


@pytest.fixture
def template_envs(monkeypatch):
    """The environment main() gives the E2B template, through a stand-in for the e2b SDK whose
    build stops the run."""
    seen: list[dict[str, str]] = []

    class Template:
        def from_image(self, image, **kwargs):
            return self

        def set_envs(self, envs):
            seen.append(dict(envs))
            return self

        def run_cmd(self, command, user=None):
            return self

        def set_user(self, user):
            return self

        def set_workdir(self, workdir):
            return self

        @staticmethod
        def build(template, **kwargs):
            raise _Published

    monkeypatch.setitem(sys.modules, "e2b", SimpleNamespace(Template=Template))
    monkeypatch.setenv("E2B_API_KEY", "test-key")
    return seen


def _run(script, monkeypatch, *argv: str, status: str = "") -> None:
    monkeypatch.setattr(
        script, "_git", lambda repo, *args: CLEAN if args[0] == "rev-parse" else status
    )
    monkeypatch.setattr(sys, "argv", ["e2b-template.py", *argv])
    with pytest.raises(_Published):
        script.main()


def test_a_given_image_is_published_without_the_checkouts_commit(
    script, monkeypatch, template_envs
):
    # An image built at commit A, published from a checkout at commit B.
    monkeypatch.setattr(
        script,
        "build_and_push_image",
        lambda **kwargs: pytest.fail("no image is built"),
    )

    _run(
        script,
        monkeypatch,
        "--image-reference",
        "example/alk@sha256:" + "a" * 64,
        "--expected-build-id",
        "a" * 40,
    )

    assert template_envs == [dict(script.HOSTED_RUNTIME_ENV)]


@pytest.mark.parametrize("dirty", [False, True], ids=["clean", "dirty"])
def test_an_image_built_here_is_published_with_the_revision_it_was_built_with(
    script, monkeypatch, template_envs, dirty
):
    built: dict = {}

    def build(**kwargs):
        built.update(kwargs)
        return script.PublishedImage(tag="example/alk:t", digest="sha256:" + "b" * 64)

    monkeypatch.setattr(script, "build_and_push_image", build)

    _run(
        script,
        monkeypatch,
        *(["--allow-dirty"] if dirty else []),
        status=" M src/fi/alk/harness/seed_contract.py" if dirty else "",
    )

    (envs,) = template_envs
    assert envs["ALK_BUILD_ID"] == built["source_revision"]
    # A dirty build records no build.
    assert _recorded(monkeypatch, envs["ALK_BUILD_ID"]) == ("" if dirty else CLEAN)


def _browser_check(script) -> str:
    catalog = json.loads((ROOT / "hosted-snapshot" / "catalog.json").read_text())
    return dict(script._base_checks(catalog))["browser-chromium"]


def test_the_image_puts_the_kits_browser_where_its_certification_looks():
    text = (ROOT / "Dockerfile.hosted").read_text()
    assert "playwright install --with-deps --no-shell chromium" in text
    assert 'ln -s "$chrome" /usr/local/bin/alk-chromium' in text
    assert "chmod -R a+rX,a-w /opt/ms-playwright" in text
    # The folder is not the default for an agent's own Playwright.
    assert "ENV PLAYWRIGHT_BROWSERS_PATH" not in text


def test_the_playwright_pin_is_set_in_one_place():
    text = (ROOT / "Dockerfile.hosted").read_text()
    assert text.count("ARG PLAYWRIGHT_VERSION=") == 1
    assert '"playwright==${PLAYWRIGHT_VERSION}"' in text
    assert "playwright==1" not in text


@pytest.mark.parametrize("compose_profile", [False, True])
def test_every_template_profile_certifies_the_browser(script, compose_profile):
    catalog = json.loads((ROOT / "hosted-snapshot" / "catalog.json").read_text())
    labels = [
        label
        for label, _ in script._base_checks(catalog, compose_profile=compose_profile)
    ]
    assert labels.count("browser-chromium") == 1


# A PNG's eight-byte signature, as a printf format.
_PNG = "\\211PNG\\r\\n\\032\\n"

_FAKE_CHROMIUM = """#!/bin/sh
# Stands in for Chromium. For --screenshot it writes PNG_BYTES. For --dump-dom it prints the DOM
# a page's script left (RENDERS=1), or only its own arguments back, as a binary that loads no page.
for arg in "$@"; do
  case "$arg" in
    --screenshot=*) printf "${PNG_BYTES}" > "${arg#--screenshot=}" ;;
  esac
done
case " $* " in
  *" --dump-dom "*)
    if [ "$RENDERS" = 1 ]; then printf '<html><head></head><body data-ready="42"></body></html>\\n'
    else printf '[ERROR] could not load page: %s\\n' "$*"; fi ;;
esac
"""


# Stands in for GNU stat with the real mode and the owner a test names, since a test can't make a
# file root's. A folder reports DIR_OWNER, anything else FILE_OWNER.
_FAKE_STAT = """#!/usr/bin/env python3
import os, stat, sys
args = sys.argv[1:]
follow = "-L" in args
args = [a for a in args if a != "-L"]
fmt, path = args[args.index("-c") + 1], args[-1]
info = os.stat(path) if follow else os.lstat(path)
owner = os.environ["DIR_OWNER" if stat.S_ISDIR(info.st_mode) else "FILE_OWNER"]
print(fmt.replace("%a", format(info.st_mode & 0o7777, "o")).replace("%U", owner))
"""


def _run_browser_check(
    script,
    tmp_path,
    *,
    mode: int,
    png_bytes: str,
    renders: bool = True,
    folder_mode: int = 0o555,
    file_owner: str = "root",
    folder_owner: str = "root",
):
    # As in the image: alk-chromium on the path is a link, in a writable folder, to the browser in
    # its own folder, so the check must follow the link for both the binary and its folder.
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "stat").write_text(_FAKE_STAT)
    (tools / "stat").chmod(0o755)
    folder = tmp_path / "browser"
    folder.mkdir()
    fake = folder / "chrome"
    fake.write_text(_FAKE_CHROMIUM)
    fake.chmod(mode)
    (tools / "alk-chromium").symlink_to(fake)
    folder.chmod(folder_mode)
    env = {
        **os.environ,
        "PATH": f"{tools}:{os.environ['PATH']}",
        "PNG_BYTES": png_bytes,
        "RENDERS": "1" if renders else "0",
        "FILE_OWNER": file_owner,
        "DIR_OWNER": folder_owner,
    }
    try:
        return subprocess.run(
            ["sh", "-c", _browser_check(script)], env=env, capture_output=True
        )
    finally:
        folder.chmod(0o755)


def test_the_browser_check_passes_a_browser_that_runs_the_page_and_screenshots(
    script, tmp_path
):
    result = _run_browser_check(script, tmp_path, mode=0o555, png_bytes=_PNG)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "case",
    [
        # Writable: an agent's user could replace the kit's browser.
        dict(mode=0o755, png_bytes=_PNG),
        # Not runnable by the agent's user.
        dict(mode=0o550, png_bytes=_PNG),
        # Wrote something that is not a PNG.
        dict(mode=0o555, png_bytes="GIF89a"),
        # Printed its own arguments back, and no page.
        dict(mode=0o555, png_bytes=_PNG, renders=False),
        # Owned by a user other than root, who can make it writable again.
        dict(mode=0o555, png_bytes=_PNG, file_owner="svc-agent"),
        # In a folder where a new file can be moved over it: owned by another user, or writable.
        dict(mode=0o555, png_bytes=_PNG, folder_owner="svc-agent"),
        dict(mode=0o555, png_bytes=_PNG, folder_mode=0o755),
    ],
    ids=[
        "writable",
        "not-runnable",
        "not-a-png",
        "no-page",
        "file-owner",
        "folder-owner",
        "folder-writable",
    ],
)
def test_the_browser_check_fails_a_browser_it_should_not_certify(
    script, tmp_path, case
):
    result = _run_browser_check(script, tmp_path, **case)
    assert result.returncode != 0


def _root_lock_probe(script) -> str:
    catalog = json.loads((ROOT / "hosted-snapshot" / "catalog.json").read_text())
    command = dict(script._base_checks(catalog))["root-locked-and-no-su-setuid"]
    # The root-lock half only; the setuid half reads this machine's own files.
    return command.split(" && test ", 1)[0]


@pytest.mark.parametrize(
    ("status", "passes"),
    [
        ("root L 2024-01-01 0 99999 7 -1\n", True),
        ("root LK 2024-01-01 0 99999 7 -1\n", True),
        ("root P 2024-01-01 0 99999 7 -1\n", False),  # a usable password
        ("root NP 2024-01-01 0 99999 7 -1\n", False),  # no password at all
        ("", False),  # what a non-root user sees: passwd prints only to stderr
    ],
)
def test_the_root_lock_probe_passes_only_a_locked_root(script, status, passes):
    probe = _root_lock_probe(script)
    assert probe.startswith("passwd -S root | ")
    shell = probe.replace("passwd -S root", "printf '%s' \"$STATUS\"", 1)
    result = subprocess.run(["sh", "-c", shell], env={**os.environ, "STATUS": status}, check=False)
    assert (result.returncode == 0) is passes


def test_the_root_lock_probe_runs_as_root_and_the_rest_as_svc_control(script):
    catalog = json.loads((ROOT / "hosted-snapshot" / "catalog.json").read_text())
    users = {label: script._base_check_user(label) for label, _ in script._base_checks(catalog)}
    assert users.pop("root-locked-and-no-su-setuid") == "root"
    assert set(users.values()) == {"svc-control"}


def _dockerfile_setuid_strip() -> str:
    text = (ROOT / "Dockerfile.hosted").read_text()
    start = text.index("RUN passwd -l root")
    return text[start : text.index("\n\n", start)]


def test_the_template_checks_every_binary_the_image_strips_setuid_from(script):
    block = _dockerfile_setuid_strip()
    stripped = re.search(r"for f in ([^;]+);", block).group(1).split()
    assert tuple(stripped) == script.SETUID_STRIPPED
    catalog = json.loads((ROOT / "hosted-snapshot" / "catalog.json").read_text())
    probe = dict(script._base_checks(catalog))["root-locked-and-no-su-setuid"]
    for path in stripped:
        assert f"test ! -u {path}" in probe


def test_the_image_fails_its_build_when_a_setuid_strip_fails(tmp_path):
    block = _dockerfile_setuid_strip().replace("\\\n", " ")
    loop = block[block.index("for f in ") :]
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.write_text("")
    second.write_text("")
    file_list = re.search(r"for f in ([^;]+);", loop).group(1)
    loop = loop.replace(file_list, f"{first} {second}", 1)

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_chmod = fake_bin / "chmod"
    fake_chmod.write_text(f'#!/bin/sh\n[ "$2" = "{first}" ] && exit 1\nexit 0\n')
    fake_chmod.chmod(0o755)

    env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}
    result = subprocess.run(["sh", "-c", loop], env=env, check=False)
    assert result.returncode != 0


def test_build_template_reapplies_root_lock_and_setuid_strip_before_svc_control(
    script, monkeypatch
):
    steps: list[tuple[str, object]] = []

    class Template:
        def from_image(self, image, **kwargs):
            steps.append(("from_image", image))
            return self

        def set_envs(self, envs):
            steps.append(("set_envs", envs))
            return self

        def run_cmd(self, command, user=None):
            steps.append(("run_cmd", (command, user)))
            return self

        def set_user(self, user):
            steps.append(("set_user", user))
            return self

        def set_workdir(self, workdir):
            steps.append(("set_workdir", workdir))
            return self

        @staticmethod
        def build(template, **kwargs):
            return SimpleNamespace(name=kwargs["name"], build_id="12345678-1234-1234-1234-1234567890ab")

    monkeypatch.setitem(sys.modules, "e2b", SimpleNamespace(Template=Template))
    script.publish_e2b_template(
        image_reference="futureagi/alk-hosted-runtime@sha256:abc",
        image_revision=CLEAN,
        source_revision=CLEAN,
        template_name="alk-hosted-test",
        template_alias=None,
        cpu_count=4,
        memory_mb=8192,
        skip_cache=False,
        api_key="test-key",
    )
    names = [name for name, _ in steps]
    assert names == ["from_image", "set_envs", "run_cmd", "set_user", "set_workdir"]
    command, user = dict(steps)["run_cmd"]
    assert user == "root"
    assert command.startswith("passwd -l root && ")
    for path in script.SETUID_STRIPPED:
        assert path in command


@pytest.mark.parametrize("compose_profile", [False, True])
def test_every_template_profile_certifies_the_process_isolation_marker(script, compose_profile):
    catalog = json.loads((ROOT / "hosted-snapshot" / "catalog.json").read_text())
    checks = dict(script._base_checks(catalog, compose_profile=compose_profile))
    command = checks["process-isolation-marker"]
    assert "test -f /opt/alk/process-isolation" in command
    assert "444:root" in command
    # The marker the check looks for is the one the image installs.
    assert "install -m 0444 /dev/null /opt/alk/process-isolation" in (ROOT / "Dockerfile.hosted").read_text()


@pytest.mark.parametrize("compose_profile", [False, True])
def test_every_template_profile_certifies_the_desktop_runtime_marker(script, compose_profile):
    catalog = json.loads((ROOT / "hosted-snapshot" / "catalog.json").read_text())
    checks = dict(script._base_checks(catalog, compose_profile=compose_profile))
    command = checks["desktop-runtime-marker"]
    assert "test -f /opt/alk/desktop-runtime" in command
    assert "test ! -L /opt/alk/desktop-runtime" in command
    assert "444:root" in command
    # The marker the check looks for is the one the image installs.
    assert "install -m 0444 /dev/null /opt/alk/desktop-runtime" in (ROOT / "Dockerfile.hosted").read_text()


def test_desktop_packages_and_marker_precede_hardening_and_readonly_locks():
    text = (ROOT / "Dockerfile.hosted").read_text()
    desktop_apt_pos = text.index("xvfb openbox x11vnc")
    root_lock_pos = text.index("RUN passwd -l root")
    utempter_strip_pos = text.index("utempter/utempter")
    marker_pos = text.index("install -m 0444 /dev/null /opt/alk/desktop-runtime")
    readonly_match = re.search(r"chmod -R a-w /opt/alk(?:\s|$)", text)
    assert readonly_match is not None

    assert desktop_apt_pos < root_lock_pos < utempter_strip_pos
    assert marker_pos < readonly_match.start()
def test_build_id_falls_back_to_image_file_when_env_is_unset_or_empty(monkeypatch, tmp_path):
    build_id_file = tmp_path / "build-id"
    build_id_file.write_text(f"{CLEAN.upper()}\n", encoding="utf-8")
    monkeypatch.setattr(seed_contract, "_BUILD_ID_PATH", build_id_file)

    monkeypatch.delenv("ALK_BUILD_ID", raising=False)
    assert seed_contract._build_id() == CLEAN

    monkeypatch.setenv("ALK_BUILD_ID", "")
    assert seed_contract._build_id() == CLEAN

    # Explicit non-empty env takes precedence over the image file (and invalid env stays empty).
    monkeypatch.setenv("ALK_BUILD_ID", "abc1234")
    assert seed_contract._build_id() == "abc1234"

    monkeypatch.setenv("ALK_BUILD_ID", f"{CLEAN}-dirty")
    assert seed_contract._build_id() == ""

    # Invalid file content is rejected when env is unset.
    monkeypatch.delenv("ALK_BUILD_ID", raising=False)
    build_id_file.write_text(f"{CLEAN}-dirty\n", encoding="utf-8")
    assert seed_contract._build_id() == ""


@pytest.mark.parametrize("compose_profile", [False, True])
def test_every_template_profile_certifies_the_build_id_file(script, compose_profile):
    catalog = json.loads((ROOT / "hosted-snapshot" / "catalog.json").read_text())
    checks = dict(script._base_checks(catalog, compose_profile=compose_profile))
    command = checks["build-id-file"]
    assert "test -f /opt/alk/build-id" in command
    assert "444:root" in command
    assert "/opt/alk/build-id" in (ROOT / "Dockerfile.hosted").read_text()


# ---------------------------------------------------------------------------
# A-D8 FineEnvs port template checks: expected-build-id, disk-free,
# port-python-imports, cli-harnesses (OQ-L1), page-render, inkscape, dry-run
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "flag_and_value",
    [
        ("--image-reference", "example/alk@sha256:" + "a" * 64),
        (
            "--template-reference",
            "alk-hosted-fineenvs:12345678-1234-1234-1234-1234567890ab",
        ),
    ],
    ids=["image-reference", "template-reference"],
)
def test_expected_build_id_is_required_for_external_image_or_template(
    script, monkeypatch, flag_and_value
):
    monkeypatch.setattr(
        script, "_git", lambda repo, *args: CLEAN if args[0] == "rev-parse" else ""
    )
    monkeypatch.setattr(
        sys, "argv", ["e2b-template.py", *flag_and_value, "--dry-run"]
    )
    with pytest.raises(SystemExit, match="--expected-build-id is required"):
        script.main()


def test_expected_build_id_defaults_to_image_revision_when_building_from_checkout(
    script,
):
    assert (
        script._resolve_expected_build_id(
            expected_build_id=None,
            image_reference=None,
            template_reference=None,
            default_build_id=CLEAN,
        )
        == CLEAN
    )
    assert (
        script._resolve_expected_build_id(
            expected_build_id="deadbeef" * 5,
            image_reference=None,
            template_reference=None,
            default_build_id=CLEAN,
        )
        == "deadbeef" * 5
    )


class _FakeSandbox:
    def __init__(
        self,
        *,
        files: dict[str, bytes | str] | None = None,
        failing_substrings: tuple[str, ...] = (),
        stdout_by_substring: dict[str, str] | None = None,
    ) -> None:
        self._files = dict(files or {})
        self._failing_substrings = failing_substrings
        self._stdout_by_substring = dict(stdout_by_substring or {})
        self.ran: list[tuple[str, str]] = []
        self.commands = SimpleNamespace(run=self._run_cmd)
        self.files = SimpleNamespace(read=self._read_file)

    def _run_cmd(self, command: str, *, user: str = "svc-control", timeout: int = 120):
        del timeout
        self.ran.append((user, command))
        for bad in self._failing_substrings:
            if bad in command:
                return SimpleNamespace(exit_code=1, stdout="", stderr=f"failed: {bad}")
        for needle, out in self._stdout_by_substring.items():
            if needle in command:
                return SimpleNamespace(exit_code=0, stdout=out, stderr="")
        return SimpleNamespace(exit_code=0, stdout="ok\n", stderr="")

    def _read_file(self, path: str, *, user: str = "svc-control", format: str = "text"):
        del user, format
        return self._files[path]


def test_build_id_matches_passes_exact_and_rejects_mismatch_or_overlay(script):
    good = _FakeSandbox(files={"/opt/alk/build-id": f"{CLEAN}\n"})
    script._verify_build_id_matches(good, CLEAN)
    assert any(
        "ALK_HOSTED_SOURCE_OVERLAY" in cmd and "fi.alk" in cmd and "/opt/alk-venv/" in cmd
        for _, cmd in good.ran
    )

    stale = _FakeSandbox(files={"/opt/alk/build-id": "f" * 40 + "\n"})
    with pytest.raises(RuntimeError, match="build-id-matches"):
        script._verify_build_id_matches(stale, CLEAN)

    overlaid = _FakeSandbox(
        files={"/opt/alk/build-id": f"{CLEAN}\n"},
        failing_substrings=("/opt/alk-venv/",),
    )
    with pytest.raises(RuntimeError, match="build-id-matches-no-overlay"):
        script._verify_build_id_matches(overlaid, CLEAN)


def test_disk_free_checks_available_kib_not_total_capacity(script):
    # Even when total capacity >= 10 GiB, < 4 GiB available MUST fail.
    low_free = _FakeSandbox(
        files={
            "/tmp/futureagi-certification-disk-capacity-kib": str(12 * 1024 * 1024),
            "/tmp/futureagi-certification-disk-free-kib": str(3 * 1024 * 1024),
        }
    )
    with pytest.raises(RuntimeError, match="disk-free"):
        script._verify_disk_free(low_free, required_free_disk_gb=4)
    assert any("print $4" in cmd and "df -Pk /work" in cmd for _, cmd in low_free.ran)

    exact_free = _FakeSandbox(
        files={"/tmp/futureagi-certification-disk-free-kib": str(4 * 1024 * 1024)}
    )
    assert script._verify_disk_free(exact_free, required_free_disk_gb=4) == 4 * 1024 * 1024


def test_cli_harness_cert_checks_open_source_and_skips_opt_in_claude_code(script):
    default_manifest = {
        "codex": {"version": "0.154.0", "binary": "/opt/cli-harnesses/codex/bin/codex"},
        "opencode": {"version": "1.18.31", "binary": "/opt/cli-harnesses/opencode/bin/opencode"},
        "mini-swe-agent": {
            "version": "2.4.6",
            "binary": "/opt/cli-harnesses/mini-swe-agent/bin/mini-swe-agent",
        },
    }
    sb = _FakeSandbox(
        files={script.CLI_HARNESSES_MANIFEST_PATH: json.dumps(default_manifest)},
        stdout_by_substring={
            "/opt/cli-harnesses/codex/bin/codex": "codex-cli 0.154.0\n",
            "/opt/cli-harnesses/opencode/bin/opencode": "opencode 1.18.31\n",
            "/opt/cli-harnesses/mini-swe-agent/bin/mini-swe-agent": "2.4.6\n",
            "find /opt/cli-harnesses -type f -name 'claude'": "",
        },
    )
    labels = script._verify_cli_harnesses(sb)
    assert "cli-harness-codex" in labels
    assert "cli-harness-opencode" in labels
    assert "cli-harness-mini-swe-agent" in labels
    assert "cli-harness-claude-code" not in labels
    # Every harness version/help probe runs as svc-agent and captures version output (not /dev/null)
    version_runs = [
        (u, c) for u, c in sb.ran if ("--version" in c or "--help" in c)
    ]
    assert len(version_runs) == 3
    assert all(u == "svc-agent" for u, _ in version_runs)
    assert all("--version >/dev/null" not in c for _, c in version_runs)

    # Mismatched CLI version output must fail certification loudly (R2-P2-T2).
    wrong_ver = _FakeSandbox(
        files={script.CLI_HARNESSES_MANIFEST_PATH: json.dumps(default_manifest)},
        stdout_by_substring={
            "/opt/cli-harnesses/codex/bin/codex": "codex-cli 0.999.0\n",
            "/opt/cli-harnesses/opencode/bin/opencode": "opencode 1.18.31\n",
            "/opt/cli-harnesses/mini-swe-agent/bin/mini-swe-agent": "2.4.6\n",
            "find /opt/cli-harnesses -type f -name 'claude'": "",
        },
    )
    with pytest.raises(RuntimeError, match="expected version '0.154.0'"):
        script._verify_cli_harnesses(wrong_ver)

    # Missing required open-source harness must fail loudly.
    broken = _FakeSandbox(
        files={
            script.CLI_HARNESSES_MANIFEST_PATH: json.dumps(
                {"codex": default_manifest["codex"]}
            )
        }
    )
    with pytest.raises(RuntimeError, match="missing required open-source"):
        script._verify_cli_harnesses(broken)


def test_fineenvs_port_base_and_desktop_checks_present(script):
    catalog = json.loads((ROOT / "hosted-snapshot" / "catalog.json").read_text())
    checks = dict(script._base_checks(catalog))
    assert "port-python-imports" in checks
    port_cmd = checks["port-python-imports"]
    for token in ("rdkit", "pyarrow", "PIL", "numpy", "Chem.MolFromSmiles"):
        assert token in port_cmd
    for forbidden in ("ortools", "soundfile"):
        assert forbidden not in port_cmd

    assert "page-render" in checks
    assert "fi.alk.harness.page_render" in checks["page-render"]
    assert "--webgl" in checks["page-render"]

    assert "inkscape-roundtrip" in checks
    assert "parse_svg" in checks["inkscape-roundtrip"]
    assert "DesktopSession" in checks["inkscape-roundtrip"]

    assert "inkscape" in catalog["binaries"]
    assert "binary-inkscape" in checks
    assert "claude-agent-sdk-bundled-cli" in checks
    assert "_bundled" in checks["claude-agent-sdk-bundled-cli"]


def test_dockerfile_hosted_fineenvs_port_and_legal_compliance():
    text = (ROOT / "Dockerfile.hosted").read_text(encoding="utf-8")
    lower = text.lower()
    assert "inkscape" in text
    assert "fontconfig" in text
    assert "--extra port-envs" in text
    assert "ARG ALK_HOSTED_SOURCE_REVISION=20261216-fineenvs-port" in text
    assert "ARG ALK_INCLUDE_PROPRIETARY_CLAUDE_CODE=0" in text

    for forbidden in ("ortools", "libsndfile1", "soundfile", "nayana", "vistacreate"):
        assert forbidden not in lower, f"forbidden token {forbidden!r} in Dockerfile.hosted"

    # Proprietary Claude Code MUST NOT be enabled by default or present in default npm lockfiles.
    pkg = json.loads((ROOT / "cli-harnesses" / "package.json").read_text(encoding="utf-8"))
    deps = pkg.get("dependencies", {})
    assert "@openai/codex" in deps
    assert "opencode-ai" in deps
    assert "@anthropic-ai/claude-code" not in deps
    lock_text = (ROOT / "cli-harnesses" / "package-lock.json").read_text(encoding="utf-8")
    assert "@anthropic-ai/claude-code" not in lock_text
    # In Dockerfile.hosted, any mention of @anthropic-ai/claude-code must stay inside the opt-in guard.
    if "@anthropic-ai/claude-code" in text:
        guard_pos = text.index('if [ "${ALK_INCLUDE_PROPRIETARY_CLAUDE_CODE}" = "1" ]')
        pkg_pos = text.index("@anthropic-ai/claude-code")
        assert pkg_pos > guard_pos


def test_desktop_apps_promotes_inkscape_app():
    from fi.alk.harness.desktop_apps import DESKTOP_APPS, INKSCAPE_APP

    assert INKSCAPE_APP in DESKTOP_APPS


def test_e2b_template_script_dry_run_exits_zero():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "e2b-template.py"), "--dry-run", "--allow-dirty"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "DRY_RUN ok" in proc.stdout
