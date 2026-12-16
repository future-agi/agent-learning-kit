#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["e2b==2.37.1"]
# ///
"""Build, publish, and certify the unified hosted ALK E2B template.

One template (`Dockerfile.hosted`) serves every hosted surface: chat, voice,
DB/MCP, Browser CUA, and Desktop CUA. E2B's Dockerfile parser does not support
the multi-stage Dockerfile.hosted, so this publisher lets Docker BuildKit build
the authoritative image, pushes that image by immutable digest, imports the
digest into E2B, and certifies every capability declared by
hosted-snapshot/catalog.json alongside the browser and desktop toolchains.

Usage from a clean ALK checkout:

    docker login
    uv run scripts/e2b-template.py \
      --env-file /path/to/platform/.env \
      --image-repository futureagi/alk-hosted-runtime \
      --template-name alk-hosted-production

For a private registry, also export E2B_REGISTRY_USERNAME and
E2B_REGISTRY_PASSWORD. Docker push authentication continues to come from the
normal Docker credential store; registry credentials are passed only to E2B so
its builder can pull the immutable image.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

E2B_SDK_VERSION = "2.37.1"
DEFAULT_IMAGE_REPOSITORY = "futureagi/alk-hosted-runtime"
DEFAULT_TEMPLATE_NAME = "alk-hosted-production"
DEFAULT_CPU_COUNT = 4
DEFAULT_MEMORY_MB = 8192
DEFAULT_DISK_GB = 10
DEFAULT_REQUIRED_FREE_DISK_GB = 4
DEFAULT_CERTIFICATION_TTL_SECONDS = 900
CLI_HARNESSES_MANIFEST_PATH = "/opt/alk/cli-harnesses.json"
OPEN_SOURCE_CLI_HARNESSES: tuple[str, ...] = ("codex", "opencode", "mini-swe-agent")
ALL_KNOWN_CLI_HARNESSES: tuple[str, ...] = (
    "codex",
    "opencode",
    "mini-swe-agent",
    "claude-code",
)

PLATFORM_BOOTSTRAP_COMMAND = (
    "install -d -o svc-control -g svc-control -m 0700 "
    "/run/futureagi /run/user/2000 && "
    "rm -f /usr/local/bin/python && "
    "printf '#!/bin/sh\\nexec /opt/alk-venv/bin/python \"$@\"\\n' "
    "> /usr/local/bin/python && chmod 0755 /usr/local/bin/python && "
    "ln -sfn /opt/alk-venv/bin/pip /usr/local/bin/pip && "
    "if [ -x /opt/alk-venv/bin/uv ]; then "
    "ln -sfn /opt/alk-venv/bin/uv /usr/local/bin/uv; fi && "
    "if [ -x /opt/alk-venv/bin/uvx ]; then "
    "ln -sfn /opt/alk-venv/bin/uvx /usr/local/bin/uvx; fi && "
    "test -x /usr/local/bin/uv && test -x /usr/local/bin/uvx"
)
HOSTED_RUNTIME_ENV = {
    "PATH": (
        "/opt/alk-venv/bin:/usr/lib/postgresql/16/bin:/opt/erlang/bin:"
        "/opt/rabbitmq/sbin:/opt/node22/bin:/usr/local/sbin:/usr/local/bin:"
        "/usr/sbin:/usr/bin:/sbin:/bin"
    ),
    "PIP_DEFAULT_TIMEOUT": "300",
    "PIP_RETRIES": "10",
    "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    "SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt",
    "PIP_CERT": "/etc/ssl/certs/ca-certificates.crt",
    "PYTHONDONTWRITEBYTECODE": "1",
    "XDG_RUNTIME_DIR": "/run/user/2000",
    "ALK_HANDLER_ISOLATION": "namespace",
}


@dataclass(frozen=True)
class PublishedImage:
    tag: str
    digest: str

    @property
    def reference(self) -> str:
        return f"{self.tag.rsplit(':', 1)[0]}@{self.digest}"


@dataclass(frozen=True)
class CertificationResult:
    sandbox_id: str
    disk_gb: int
    checks: tuple[str, ...]
    free_disk_kib: int = 0


def _run(
    command: list[str],
    *,
    cwd: Path,
    capture: bool = False,
) -> str:
    print("+", " ".join(command), flush=True)
    completed = subprocess.run(
        command,
        cwd=cwd,
        check=True,
        text=True,
        capture_output=capture,
    )
    return completed.stdout.strip() if capture else ""


def _git(repo: Path, *args: str) -> str:
    return _run(["git", *args], cwd=repo, capture=True)


def _load_selected_env(path: Path) -> None:
    if not path.is_file():
        raise SystemExit(f"environment file not found: {path}")
    allowed = {
        "E2B_API_KEY",
        "E2B_REGISTRY_USERNAME",
        "E2B_REGISTRY_PASSWORD",
    }
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line.removeprefix("export ").lstrip()
        name, value = line.split("=", 1)
        name = name.strip()
        if name not in allowed or name in os.environ:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        os.environ[name] = value


def _load_catalog(path: Path) -> dict[str, Any]:
    try:
        catalog = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"invalid hosted catalog {path}: {exc}") from exc
    if catalog.get("schema_version") != "futureagi.hosted-snapshot-catalog.v1":
        raise SystemExit("unsupported hosted catalog schema")
    runtimes = catalog.get("runtimes")
    engines = catalog.get("engines")
    binaries = catalog.get("binaries")
    if not isinstance(runtimes, dict) or not isinstance(engines, dict):
        raise SystemExit("hosted catalog must declare runtimes and engines")
    if not isinstance(binaries, list):
        raise SystemExit("hosted catalog must declare binaries")
    supported_engines = {"postgres", "redis", "rabbitmq"}
    unknown = set(engines) - supported_engines
    if unknown:
        raise SystemExit(
            "certifier has no behavioral check for catalog engines: "
            + ", ".join(sorted(unknown))
        )
    return catalog


def _assert_clean_checkout(repo: Path, *, allow_dirty: bool) -> bool:
    """Whether the checkout has changes (only possible with --allow-dirty)."""
    dirty = _git(repo, "status", "--porcelain")
    if dirty and not allow_dirty:
        raise SystemExit(
            "refusing to publish from a dirty tracked checkout; commit the release "
            "or pass --allow-dirty for an explicit local experiment"
        )
    return bool(dirty)


def _resolve_expected_build_id(
    *,
    expected_build_id: str | None,
    image_reference: str | None,
    template_reference: str | None,
    default_build_id: str | None,
) -> str:
    """Resolve the /opt/alk/build-id content certification must enforce.

    When certifying an externally supplied --image-reference or --template-reference,
    --expected-build-id is strictly required so an old image cannot silently pass.
    """
    explicit = (expected_build_id or "").strip()
    if image_reference or template_reference:
        if not explicit:
            raise SystemExit(
                "--expected-build-id is required when using --image-reference "
                "or --template-reference"
            )
        return explicit
    resolved = explicit or (default_build_id or "").strip()
    if not resolved:
        raise SystemExit("expected build id must not be empty")
    return resolved


def _image_revision(source_revision: str, *, dirty: bool) -> str:
    """The revision an image built here is labelled with, which Dockerfile.hosted also makes the
    build id its readings record. A dirty checkout's code is not its HEAD: the suffix keeps the
    label telling and fails the build id's hex rule, so its readings record no build."""
    return f"{source_revision}-dirty" if dirty else source_revision


def _template_envs(image_revision: str | None) -> dict[str, str]:
    """The template's environment. The image carries ALK_BUILD_ID, but the template does not
    count on the image's ENV reaching the process (HOSTED_RUNTIME_ENV repeats it), so the id is
    set here too, only for an image this run built, with the value the image was built with. A
    given --image-reference keeps whatever its own image says."""
    if image_revision is None:
        return dict(HOSTED_RUNTIME_ENV)
    return {**HOSTED_RUNTIME_ENV, "ALK_BUILD_ID": image_revision}


def _parse_image_digest(metadata_path: Path) -> str:
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    digest = str(metadata.get("containerimage.digest") or "")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise SystemExit(
            "BuildKit did not return an immutable containerimage.digest; "
            f"metadata keys={sorted(metadata)}"
        )
    return digest


def _desktop_checks() -> list[tuple[str, str]]:
    """Certification checks for the Desktop CUA runtime in the unified hosted template."""
    return [
        (
            "desktop-runtime-marker",
            (
                "test -f /opt/alk/desktop-runtime && "
                "test ! -L /opt/alk/desktop-runtime && "
                "test \"$(stat -c '%a:%U' /opt/alk/desktop-runtime)\" = 444:root"
            ),
        ),
        (
            "desktop-x11-tools",
            (
                "command -v Xvfb >/dev/null && command -v openbox >/dev/null && "
                "command -v xdotool >/dev/null && command -v xauth >/dev/null && "
                "command -v scrot >/dev/null && command -v wmctrl >/dev/null && "
                "command -v xclip >/dev/null && command -v ffmpeg >/dev/null && "
                "command -v alk-chromium >/dev/null"
            ),
        ),
        (
            "desktop-atspi-dbus",
            (
                "command -v dbus-daemon >/dev/null && "
                "/usr/bin/python3 -c \"import gi; gi.require_version('Atspi', '2.0'); from gi.repository import Atspi\""
            ),
        ),
        (
            "desktop-app-inventory",
            (
                '/opt/alk-venv/bin/python -c "import shutil,sys; '
                "from fi.alk.harness.desktop_apps import DESKTOP_APPS; "
                "m=[a.binary for a in DESKTOP_APPS if shutil.which(a.binary) is None]; "
                "sys.exit('missing desktop apps: '+' '.join(m)) if m else None\""
            ),
        ),
        (
            "desktop-no-utmp-setgid",
            "! find /usr/lib -path '*/utempter/utempter' -perm -2000 | grep -q .",
        ),
        (
            "desktop-session-live",
            """/opt/alk-venv/bin/python - <<'PY'
import pathlib, tempfile
from fi.alk.harness.desktop_door import DesktopSession

with tempfile.TemporaryDirectory() as d:
    session = DesktopSession(pathlib.Path(d), start_browser=False)
    try:
        session.start()
        assert session.screenshot()[:8] == b"\\x89PNG\\r\\n\\x1a\\n"
        assert session.dbus_address
    finally:
        session.close()
PY""",
        ),
        (
            "inkscape-roundtrip",
            """/opt/alk-venv/bin/python - <<'PY'
import pathlib, subprocess, tempfile
from fi.alk.harness.desktop_door import DesktopSession
from fi.alk.harness.surface_artifacts import parse_svg

ver = subprocess.run(["inkscape", "--version"], capture_output=True, text=True, check=True)
assert "Inkscape" in ver.stdout, ver.stdout

fixture = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="240" viewBox="0 0 320 240">'
    '<rect id="box1" x="20" y="30" width="120" height="80" fill="#2563eb"/>'
    '<text id="lbl1" x="40" y="150" font-size="24">ALK</text>'
    '</svg>'
)
with tempfile.TemporaryDirectory() as d:
    root = pathlib.Path(d)
    src_svg = root / "in.svg"
    out_svg = root / "out.svg"
    src_svg.write_text(fixture, encoding="utf-8")
    subprocess.run(
        ["inkscape", str(src_svg), "--export-plain-svg", f"--export-filename={out_svg}"],
        capture_output=True,
        text=True,
        check=True,
    )
    doc = parse_svg(out_svg.read_text(encoding="utf-8"), workspace_dir=root)
    assert doc["schema_version"] == "alk.design-document.v1"
    assert doc["width"] == 320.0 and doc["height"] == 240.0
    assert any(el["kind"] == "shape" for el in doc["elements"])
    assert any(el["kind"] == "text" and "ALK" in el["text"] for el in doc["elements"])

    session = DesktopSession(
        root / "session",
        start_browser=False,
        app="inkscape",
        design_width=320,
        design_height=240,
    )
    try:
        session.start()
        assert session.screenshot()[:8] == b"\\x89PNG\\r\\n\\x1a\\n"
        assert session.app_exit_status() is None
    finally:
        session.close()
PY""",
        ),
    ]


def build_and_push_image(
    *,
    repo: Path,
    repository: str,
    image_tag: str,
    source_revision: str,
    no_cache: bool,
) -> PublishedImage:
    dockerfile = repo / "Dockerfile.hosted"
    if not dockerfile.is_file():
        raise SystemExit(f"missing {dockerfile}")
    tag = f"{repository}:{image_tag}"
    with tempfile.TemporaryDirectory(prefix="alk-e2b-image-") as temporary:
        metadata_path = Path(temporary) / "metadata.json"
        command = [
            "docker",
            "buildx",
            "build",
            "--platform",
            "linux/amd64",
            "--file",
            str(dockerfile),
            "--build-arg",
            f"ALK_HOSTED_SOURCE_REVISION={source_revision}",
            "--tag",
            tag,
            "--metadata-file",
            str(metadata_path),
            "--provenance=false",
            "--sbom=false",
            "--push",
        ]
        if no_cache:
            command.append("--no-cache")
        command.append(str(repo))
        _run(command, cwd=repo)
        digest = _parse_image_digest(metadata_path)
    print(f"IMAGE_TAG={tag}")
    print(f"IMAGE_DIGEST={digest}")
    print(f"IMAGE_REFERENCE={repository}@{digest}")
    return PublishedImage(tag=tag, digest=digest)


def _build_log(entry: Any) -> None:
    message = getattr(entry, "message", None)
    print(message if message is not None else entry, flush=True)


def publish_e2b_template(
    *,
    image_reference: str,
    template_name: str,
    template_alias: str | None,
    cpu_count: int,
    memory_mb: int,
    source_revision: str,
    image_revision: str | None,
    api_key: str,
    skip_cache: bool,
):
    from e2b import Template

    registry_username = os.environ.get("E2B_REGISTRY_USERNAME") or None
    registry_password = os.environ.get("E2B_REGISTRY_PASSWORD") or None
    if bool(registry_username) != bool(registry_password):
        raise SystemExit(
            "E2B_REGISTRY_USERNAME and E2B_REGISTRY_PASSWORD must be supplied together"
        )
    image_kwargs: dict[str, str] = {}
    if registry_username and registry_password:
        image_kwargs = {
            "username": registry_username,
            "password": registry_password,
        }
    template = (
        Template()
        .from_image(image_reference, **image_kwargs)
        .set_envs(_template_envs(image_revision))
        .run_cmd(_root_lock_and_setuid_strip_command(), user="root")
        .set_user("svc-control")
        .set_workdir("/work")
    )
    build = Template.build(
        template,
        name=template_name,
        alias=template_alias,
        tags=["hosted-production", f"alk-{source_revision[:12]}"],
        cpu_count=cpu_count,
        memory_mb=memory_mb,
        skip_cache=skip_cache,
        api_key=api_key,
        on_build_logs=_build_log,
    )
    if not build.build_id or not build.name:
        raise SystemExit(f"E2B returned an incomplete build result: {build!r}")
    reference = f"{build.name}:{build.build_id}"
    print(f"E2B_TEMPLATE_NAME={build.name}")
    print(f"E2B_TEMPLATE_BUILD_ID={build.build_id}")
    print(f"E2B_TEMPLATE_REFERENCE={reference}")
    return build, reference


def _sandbox_command(
    sandbox: Any,
    command: str,
    *,
    label: str,
    user: str = "svc-control",
    timeout: int = 120,
) -> str:
    result = sandbox.commands.run(command, user=user, timeout=timeout)
    exit_code = int(getattr(result, "exit_code", 1))
    stdout = str(getattr(result, "stdout", "") or "")
    stderr = str(getattr(result, "stderr", "") or "")
    if exit_code != 0:
        tail = "\n".join(part for part in (stdout[-2000:], stderr[-2000:]) if part)
        raise RuntimeError(f"certification failed [{label}] exit={exit_code}\n{tail}")
    print(f"CERTIFIED {label}")
    return stdout


# Exits 0 only when `passwd -S root` printed a status line and it reads locked. As a non-root user `passwd -S root`
# writes nothing to stdout, so an empty input must fail rather than pass.
ROOT_LOCK_AWK = '{seen = 1; bad = ($2 != "L" && $2 != "LK")} END {exit (!seen || bad)}'

# Base checks that must run as a user other than svc-control: only root can read root's password status.
BASE_CHECK_USERS = {"root-locked-and-no-su-setuid": "root"}

# Every binary Dockerfile.hosted strips setuid from; the certification checks each one.
SETUID_STRIPPED = ("/bin/su", "/usr/bin/newgrp", "/usr/bin/chsh", "/usr/bin/chfn", "/usr/bin/gpasswd")


def _root_lock_and_setuid_strip_command() -> str:
    # E2B's base provisioning resets root's password state (NP) and reinstalls /bin/su with setuid
    # after importing the Docker image, so re-apply Dockerfile.hosted's hardening in the builder.
    paths = " ".join(SETUID_STRIPPED)
    return f'passwd -l root && for f in {paths}; do if [ -e "$f" ]; then chmod u-s "$f" || exit 1; fi; done'


def _base_check_user(label: str) -> str:
    return BASE_CHECK_USERS.get(label, "svc-control")


def _base_checks(catalog: dict[str, Any], *, compose_profile: bool = False) -> list[tuple[str, str]]:
    checks: list[tuple[str, str]] = [
        (
            "control-layout",
            (
                "test \"$(stat -c '%a:%U:%G' /run/futureagi)\" = "
                "'700:svc-control:svc-control' && "
                "test \"$(stat -c '%a:%U:%G' /run/user/2000)\" = "
                "'700:svc-control:svc-control' && "
                "test \"$(stat -c '%a:%U:%G' /work)\" = "
                "'755:svc-control:svc-control' && "
                "test \"$(stat -c '%a:%U:%G' /work/artifacts)\" = "
                "'755:svc-control:svc-control'"
            ),
        ),
        (
            # The harness's own source, the grader among it, is root-owned with no write bit: the tested agent shares
            # this user under fixed_user and must not be able to rewrite it.
            "harness-source-read-only",
            (
                "/opt/alk-venv/bin/python -c 'import sys; from fi.alk.harness.privilege import writable_harness_source as w; "
                "found = w(); print(*found[:20], sep=chr(10)); sys.exit(1 if found else 0)'"
            ),
        ),
        (
            # The marker that tells the platform this image runs each customer process as its own
            # OS user (Dockerfile.hosted). A template without it would be started without that
            # isolation, so its absence fails certification instead of passing silently.
            "process-isolation-marker",
            (
                "test -f /opt/alk/process-isolation && "
                "test ! -L /opt/alk/process-isolation && "
                "test \"$(stat -c '%a:%U' /opt/alk/process-isolation)\" = 444:root"
            ),
        ),
        (
            # Image-baked build id read by seed_contract._build_id() when command sessions do not
            # inherit the image's Dockerfile ENV.
            "build-id-file",
            (
                "test -f /opt/alk/build-id && "
                "test ! -L /opt/alk/build-id && "
                "test \"$(stat -c '%a:%U' /opt/alk/build-id)\" = 444:root"
            ),
        ),
        (
            "service-users",
            (
                'test "$(id -u svc-control)" = 2000 && '
                'test "$(id -u svc-agent)" = 2001 && '
                'test "$(id -u svc-tools)" = 2002 && '
                'test "$(id -u svc-data)" = 2003 && '
                'test "$(id -u svc-door)" = 2004'
            ),
        ),
        (
            "subordinate-id-ranges",
            '/opt/alk-venv/bin/python -c "from fi.alk.harness.world.handler_host import check_subordinate_ranges; check_subordinate_ranges()"',
        ),
        (
            "root-locked-and-no-su-setuid",
            (
                f"passwd -S root | awk '{ROOT_LOCK_AWK}' && "
                + " && ".join(f"test ! -u {path}" for path in SETUID_STRIPPED)
            ),
        ),
        (
            "alk-import",
            (
                "/opt/alk-venv/bin/python -c 'import fi.alk.harness.hosted_entrypoint, "
                "fi.alk.harness.bundle_author_v2'"
            ),
        ),
        (
            "no-container-runtime",
            (
                "test ! -e /var/run/docker.sock && ! command -v docker && "
                "! command -v dockerd && ! command -v docker-compose"
            ),
        ),
        (
            "no-heavy-ml-packages",
            """python - <<'PY'
from importlib.metadata import distributions

blocked = {
    "sentence-transformers",
    "tensorflow",
    "torch",
    "torchaudio",
    "torchvision",
    "transformers",
}
installed = {
    str(distribution.metadata["Name"]).lower()
    for distribution in distributions()
    if distribution.metadata["Name"]
}
present = sorted(blocked & installed)
if present:
    raise SystemExit("forbidden heavyweight ML packages: " + ", ".join(present))
PY""",
        ),
        (
            "port-python-imports",
            """/opt/alk-venv/bin/python - <<'PY'
import defusedxml.ElementTree as DefusedET
import numpy as np
import pyarrow as pa
from PIL import Image
from rdkit import Chem

mol = Chem.MolFromSmiles("CCO")
assert mol is not None and mol.GetNumAtoms() == 3
tbl = pa.table({"x": pa.array([1, 2, 3])})
assert tbl.num_rows == 3
img = Image.new("RGB", (4, 4), (10, 20, 30))
assert img.size == (4, 4)
arr = np.arange(4, dtype=np.float32)
assert float(arr.sum()) == 6.0
root = DefusedET.fromstring(b"<svg width='10' height='10'/>")
assert root.attrib["width"] == "10"
PY""",
        ),
    ]
    checks.append(
        (
            "page-render",
            """/opt/alk-venv/bin/python - <<'PY'
import pathlib, subprocess, tempfile

html = (
    '<!doctype html><html><body>'
    '<canvas id="c" width="64" height="64"></canvas>'
    '<script>'
    'const c = document.getElementById("c");'
    'const gl = c.getContext("webgl") || c.getContext("experimental-webgl");'
    'if (!gl) throw new Error("no webgl context");'
    'gl.clearColor(0.2, 0.6, 0.9, 1.0);'
    'gl.clear(gl.COLOR_BUFFER_BIT);'
    '</script></body></html>'
)
with tempfile.TemporaryDirectory() as d:
    root = pathlib.Path(d)
    in_html = root / "in.html"
    out_png = root / "out.png"
    in_html.write_text(html, encoding="utf-8")
    proc = subprocess.run(
        [
            "/opt/alk-venv/bin/python",
            "-m",
            "fi.alk.harness.page_render",
            str(in_html),
            str(out_png),
            "--width",
            "64",
            "--height",
            "64",
            "--webgl",
            "--canvas",
            "#c",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"rc={proc.returncode} stderr={proc.stderr}"
    data = out_png.read_bytes()
    assert data[:8] == b"\\x89PNG\\r\\n\\x1a\\n" and len(data) > 64
PY""",
        )
    )
    checks.append(
        (
            # The kit's browser for browser agents (Dockerfile.hosted): any service user can run it,
            # and it starts headless, runs a page's script and writes a screenshot with no network.
            # The marker is one only the page's script writes, never text on the command line.
            # Root owns the binary and its folder and neither is writable, so no service user can
            # change the binary or move another file over it.
            "browser-chromium",
            (
                "b=\"$(command -v alk-chromium)\" && "
                "test \"$(stat -L -c '%a:%U' \"$b\")\" = 555:root && "
                "test \"$(stat -c '%a:%U' \"$(dirname \"$(readlink -f \"$b\")\")\")\" = 555:root && "
                "profile=\"$(mktemp -d)\" && "
                "alk-chromium --headless=new --no-sandbox --disable-gpu --no-first-run "
                "--user-data-dir=\"$profile\" --dump-dom "
                "'data:text/html,<body><script>document.body.dataset.ready=6*7</script>' "
                "| grep -q 'data-ready=\"42\"' && "
                "alk-chromium --headless=new --no-sandbox --disable-gpu --no-first-run "
                "--user-data-dir=\"$profile\" --window-size=800,600 "
                "--screenshot=\"$profile/shot.png\" "
                "'data:text/html,<p>alk-browser-ready</p>' && "
                "test \"$(head -c 8 \"$profile/shot.png\" | od -An -tx1 | tr -d ' \\n')\" = "
                "89504e470d0a1a0a && "
                "rm -rf \"$profile\""
            ),
        )
    )
    checks.extend(_desktop_checks())
    for version in catalog["runtimes"].get("python", []):
        token = re.sub(r"[^0-9.]", "", str(version))
        if not re.fullmatch(r"\d+\.\d+", token):
            raise SystemExit(f"invalid Python catalog version: {version!r}")
        checks.append(
            (
                f"python-{token}",
                (
                    f"python{token} -c 'import encodings,sys; "
                    f"assert sys.version_info[:2] == ({token.replace('.', ', ')})' && "
                    f"python{token} -m venv /tmp/cert-python-{token} && "
                    f"/tmp/cert-python-{token}/bin/python -c 'import encodings' && "
                    f"rm -rf /tmp/cert-python-{token}"
                ),
            )
        )
    for version in catalog["runtimes"].get("node", []):
        major = str(version)
        if not major.isdigit():
            raise SystemExit(f"invalid Node catalog version: {version!r}")
        checks.append(
            (
                f"node-{major}",
                (
                    f'node{major} -e \'if (process.versions.node.split(".")[0] !== '
                    f'"{major}") process.exit(1)\' && npm{major} --version'
                ),
            )
        )
    for binary in catalog["binaries"]:
        name = str(binary)
        if not re.fullmatch(r"[a-zA-Z0-9._+-]+", name):
            raise SystemExit(f"invalid binary catalog entry: {binary!r}")
        version_flag = "-version" if name == "ffmpeg" else "--version"
        checks.append((f"binary-{name}", f"command -v {name} && {name} {version_flag}"))
    if compose_profile:
        checks = [(label, command) for label, command in checks if label != "no-container-runtime"]
        checks.append(("hosted-compose-profile", """python - <<'PY_CHECK'
import os, socket, stat
from pathlib import Path
from fi.alk.harness.hosted_compose_bootstrap import _load_profile
profile = _load_profile()
assert profile is not None
assert os.getuid() == profile.client_uid
for path in Path("/usr/local").rglob("*"):
    info = path.lstat()
    assert info.st_uid == 0, str(path)
    if not stat.S_ISLNK(info.st_mode):
        assert not info.st_mode & 0o022, (str(path), oct(stat.S_IMODE(info.st_mode)))
for raw in (
    "/usr/local/bin", "/usr/local/sbin", "/usr/bin", "/usr/sbin", "/bin", "/sbin",
    "/opt/alk-venv/bin/python", "/usr/bin/docker", "/usr/bin/dockerd",
    "/usr/bin/containerd", "/usr/bin/runc", "/usr/bin/timeout",
    "/usr/libexec/docker/cli-plugins/docker-compose",
):
    lexical = Path(raw)
    resolved = lexical.resolve(strict=True)
    for path in {lexical, resolved, *lexical.parents, *resolved.parents}:
        info = path.stat()
        assert info.st_uid == 0 and not info.st_mode & 0o022, (str(path), info.st_uid, oct(stat.S_IMODE(info.st_mode)))
assert stat.S_ISSOCK(Path(profile.initialize_socket).stat().st_mode)
try:
    connection = socket.socket(socket.AF_UNIX)
    connection.connect(profile.docker_socket)
except PermissionError:
    pass
else:
    raise AssertionError("controller reached private Docker socket")
assert not Path('/var/run/docker.sock').exists()
PY_CHECK"""))
    return checks


def _postgres_check(version: str) -> str:
    return f"""
set -eu
test "$(postgres --version | sed -E 's/.* ([0-9]+).*/\\1/')" = {version}
root=$(mktemp -d /tmp/alk-postgres-cert.XXXXXX)
cleanup() {{
  /usr/lib/postgresql/{version}/bin/pg_ctl -D "$root/data" -m immediate stop >/dev/null 2>&1 || true
  rm -rf "$root"
}}
trap cleanup EXIT
initdb -D "$root/data" --no-locale --encoding=UTF8 >/dev/null
postgres -D "$root/data" -k "$root" -p 55432 >"$root/postgres.log" 2>&1 &
for _ in $(seq 1 60); do
  pg_isready -h "$root" -p 55432 >/dev/null 2>&1 && break
  sleep 0.25
done
pg_isready -h "$root" -p 55432 >/dev/null
psql -h "$root" -p 55432 -d postgres -Atqc 'select 1' | grep -qx 1
cleanup
trap - EXIT
""".strip()


def _redis_check(version: str) -> str:
    major = version.split(".", 1)[0]
    return f"""
set -eu
redis-server --version | grep -Eq 'v={re.escape(major)}\\.'
root=$(mktemp -d /tmp/alk-redis-cert.XXXXXX)
cleanup() {{
  redis-cli -h 127.0.0.1 -p 56379 shutdown nosave >/dev/null 2>&1 || true
  rm -rf "$root"
}}
trap cleanup EXIT
redis-server --bind 127.0.0.1 --port 56379 --dir "$root" --daemonize yes
for _ in $(seq 1 40); do
  redis-cli -h 127.0.0.1 -p 56379 ping 2>/dev/null | grep -qx PONG && break
  sleep 0.25
done
redis-cli -h 127.0.0.1 -p 56379 ping | grep -qx PONG
cleanup
trap - EXIT
""".strip()


def _rabbitmq_check(version: str) -> str:
    major_minor = ".".join(version.split(".")[:2])
    return f"""
export PATH=/opt/erlang/bin:/opt/rabbitmq/sbin:/usr/local/bin:/usr/bin:/bin
set -eu
rabbitmqctl version | grep -Eq '^{re.escape(major_minor)}\\.'
root=$(mktemp -d /tmp/alk-rabbitmq-cert.XXXXXX)
cleanup() {{
  RABBITMQ_NODENAME=alk_cert@localhost rabbitmqctl -q stop >/dev/null 2>&1 || true
  rm -rf "$root"
}}
trap cleanup EXIT
mkdir -p "$root/home" "$root/mnesia" "$root/log"
printf '%s\n' '[rabbitmq_management].' > "$root/enabled_plugins"
cat > "$root/rabbitmq.conf" <<'EOF'
listeners.tcp.default = 55672
management.tcp.port = 55673
default_user = harness
default_pass = harness-cert
loopback_users.guest = false
EOF
export HOME="$root/home"
export RABBITMQ_NODENAME=alk_cert@localhost
export RABBITMQ_NODE_PORT=55672
export RABBITMQ_DIST_PORT=55674
export RABBITMQ_CONFIG_FILE="$root/rabbitmq"
export RABBITMQ_ENABLED_PLUGINS_FILE="$root/enabled_plugins"
export RABBITMQ_MNESIA_BASE="$root/mnesia"
export RABBITMQ_LOG_BASE="$root/log"
export RABBITMQ_SERVER_ADDITIONAL_ERL_ARGS='+S 2:2 +SDcpu 1 +SDio 1'
rabbitmq-server -detached
for _ in $(seq 1 120); do
  rabbitmq-diagnostics -q ping >/dev/null 2>&1 && break
  sleep 0.5
done
rabbitmq-diagnostics -q ping >/dev/null
rabbitmq-plugins list -e -m | grep -qx rabbitmq_management
cleanup
trap - EXIT
""".strip()


def _verify_build_id_matches(sandbox: Any, expected_build_id: str) -> None:
    """Verify /opt/alk/build-id matches expected_build_id verbatim and fi.alk resolves inside /opt/alk-venv/."""
    expected = str(expected_build_id or "").strip()
    if not expected:
        raise ValueError("expected_build_id must be a non-empty string")
    _sandbox_command(
        sandbox,
        (
            'test -z "${ALK_HOSTED_SOURCE_OVERLAY:-}" && '
            '/opt/alk-venv/bin/python -c "'
            "import fi.alk; p = str(getattr(fi.alk, '__file__', '') or ''); "
            "assert p.startswith('/opt/alk-venv/'), f'unexpected fi.alk.__file__={p!r}'\""
        ),
        label="build-id-matches-no-overlay",
    )
    raw = sandbox.files.read("/opt/alk/build-id", user="svc-control")
    if isinstance(raw, (bytes, bytearray)):
        actual = raw.decode("utf-8", errors="replace").strip()
    else:
        actual = str(raw).strip()
    if actual != expected:
        raise RuntimeError(
            f"certification failed [build-id-matches]: /opt/alk/build-id={actual!r}, "
            f"expected {expected!r}"
        )
    print(f"CERTIFIED build-id-matches {actual}")


def _verify_cli_harnesses(sandbox: Any) -> list[str]:
    """Certify installed Path B CLI harnesses offline as svc-agent against /opt/alk/cli-harnesses.json."""
    _sandbox_command(
        sandbox,
        (
            f"test -f {CLI_HARNESSES_MANIFEST_PATH} && "
            f"test ! -L {CLI_HARNESSES_MANIFEST_PATH} && "
            f"test \"$(stat -c '%a:%U' {CLI_HARNESSES_MANIFEST_PATH})\" = 444:root && "
            "test -d /opt/cli-harnesses && "
            "! find /opt/cli-harnesses ! -type l -perm /0222 | grep -q ."
        ),
        label="cli-harnesses-manifest-and-readonly",
    )
    raw_manifest = sandbox.files.read(CLI_HARNESSES_MANIFEST_PATH, user="svc-control")
    if isinstance(raw_manifest, (bytes, bytearray)):
        manifest_text = raw_manifest.decode("utf-8")
    else:
        manifest_text = str(raw_manifest)
    try:
        manifest = json.loads(manifest_text)
    except ValueError as exc:
        raise RuntimeError(
            f"certification failed [cli-harnesses-manifest]: invalid JSON: {exc}"
        ) from exc
    if not isinstance(manifest, dict):
        raise RuntimeError(
            "certification failed [cli-harnesses-manifest]: manifest must be a JSON object"
        )
    missing_oss = [name for name in OPEN_SOURCE_CLI_HARNESSES if name not in manifest]
    if missing_oss:
        raise RuntimeError(
            "certification failed [cli-harnesses-manifest]: missing required open-source "
            f"CLI harnesses: {', '.join(missing_oss)}"
        )

    labels: list[str] = ["cli-harnesses-manifest-and-readonly"]
    for name in sorted(manifest):
        if name not in ALL_KNOWN_CLI_HARNESSES:
            raise RuntimeError(
                f"certification failed [cli-harnesses-manifest]: unknown harness {name!r}"
            )
        entry = manifest[name]
        if not isinstance(entry, dict):
            raise RuntimeError(
                f"certification failed [cli-harness-{name}]: manifest entry must be an object"
            )
        binary = str(entry.get("binary") or "").strip()
        version = str(entry.get("version") or "").strip()
        if not version or not re.fullmatch(
            r"/opt/cli-harnesses/[a-zA-Z0-9._/+-]+", binary
        ):
            raise RuntimeError(
                f"certification failed [cli-harness-{name}]: invalid manifest entry {entry!r}"
            )
        label = f"cli-harness-{name}"
        if name == "mini-swe-agent":
            probe_cmd = (
                f'HOME="$h" XDG_CONFIG_HOME="$h" XDG_CACHE_HOME="$h" "{binary}" --help >/dev/null 2>&1 && '
                f'"$(dirname "{binary}")/python" -c '
                "\"import importlib.metadata as m; print(m.version('mini-swe-agent'))\" 2>&1"
            )
        else:
            probe_cmd = (
                f'HOME="$h" XDG_CONFIG_HOME="$h" XDG_CACHE_HOME="$h" "{binary}" --version 2>&1'
            )
        probe_out = _sandbox_command(
            sandbox,
            (
                f'test -x "{binary}" && test ! -w "{binary}" && '
                'h="$(mktemp -d /tmp/alk-cli-cert.XXXXXX)" && '
                'trap \'rm -rf "$h"\' EXIT && '
                f"{probe_cmd}"
            ),
            label=label,
            user="svc-agent",
        )
        if version not in probe_out:
            raise RuntimeError(
                f"certification failed [{label}]: expected version {version!r} in output, "
                f"got {probe_out.strip()!r}"
            )
        labels.append(label)

    if "claude-code" not in manifest:
        print(
            "SKIPPED cli-harness-claude-code (proprietary opt-in harness not in manifest; OQ-L1)"
        )
    return labels


def _verify_disk_free(
    sandbox: Any,
    *,
    required_free_disk_gb: int = DEFAULT_REQUIRED_FREE_DISK_GB,
) -> int:
    """Verify /work has at least required_free_disk_gb GiB of AVAILABLE free space (df -Pk col 4)."""
    free_path = "/tmp/futureagi-certification-disk-free-kib"
    _sandbox_command(
        sandbox,
        f"df -Pk /work | awk 'NR == 2 {{print $4}}' > {free_path}",
        label="disk-free",
    )
    free_output = sandbox.files.read(free_path, user="svc-control")
    if isinstance(free_output, (bytes, bytearray)):
        free_text = free_output.decode("utf-8")
    else:
        free_text = str(free_output)
    free_kib = int(free_text.strip())
    required_kib = required_free_disk_gb * 1024 * 1024
    free_gb = free_kib // (1024 * 1024)
    if free_kib < required_kib:
        raise RuntimeError(
            f"certification failed [disk-free]: {free_kib} KiB ({free_gb} GiB) available "
            f"in /work, {required_kib} KiB ({required_free_disk_gb} GiB) required"
        )
    print(f"CERTIFIED disk-free {free_gb} GiB available ({free_kib} KiB)")
    return free_kib


def certify_template(
    *,
    reference: str,
    catalog: dict[str, Any],
    catalog_path: Path,
    api_key: str,
    ttl_seconds: int,
    required_disk_gb: int,
    expected_build_id: str,
    required_free_disk_gb: int = DEFAULT_REQUIRED_FREE_DISK_GB,
    compose_profile: bool = False,
) -> CertificationResult:
    from e2b import Sandbox

    sandbox = Sandbox.create(
        template=reference,
        timeout=ttl_seconds,
        secure=True,
        allow_internet_access=False,
        api_key=api_key,
        request_timeout=300,
    )
    checks: list[str] = []
    try:
        _sandbox_command(
            sandbox,
            PLATFORM_BOOTSTRAP_COMMAND,
            label="platform-bootstrap",
            user="root",
            timeout=60,
        )
        checks.append("platform-bootstrap")
        _sandbox_command(
            sandbox,
            "uv --version && uvx --version",
            label="uv-toolchain",
        )
        checks.append("uv-toolchain")
        _sandbox_command(
            sandbox,
            "/opt/alk-venv/bin/python -c "
            "'import importlib.util as u, fi.alk.harness.chat_worker as w, os; "
            "raise SystemExit(not os.path.exists(u.cache_from_source(w.__file__)))'",
            label="bytecode",
        )
        checks.append("bytecode")

        expected_catalog = catalog_path.read_bytes()
        actual_catalog = sandbox.files.read(
            "/opt/alk/hosted-snapshot-catalog.json",
            format="bytes",
            user="svc-control",
        )
        if bytes(actual_catalog) != expected_catalog:
            raise RuntimeError(
                "certification failed [catalog]: template catalog differs from checkout"
            )
        expected_digest = hashlib.sha256(expected_catalog).hexdigest()
        print(f"CERTIFIED catalog sha256:{expected_digest}")
        checks.append("catalog")
        _sandbox_command(
            sandbox,
            "command -v uv >/dev/null && command -v uvx >/dev/null && "
            "uv --version && uvx --version",
            label="binary-uv",
        )
        checks.append("binary-uv")

        for label, command in _base_checks(catalog, compose_profile=compose_profile):
            _sandbox_command(sandbox, command, label=label, user=_base_check_user(label))
            checks.append(label)
        _verify_build_id_matches(sandbox, expected_build_id)
        checks.append("build-id-matches")
        checks.extend(_verify_cli_harnesses(sandbox))
        _sandbox_command(
            sandbox,
            (
                "/opt/alk-venv/bin/python -c 'from fi.alk.harness.privilege import set_no_new_privs; "
                "set_no_new_privs(); "
                "s = open(\"/proc/self/status\").read(); "
                "assert next(l.split(\":\", 1)[1].strip() for l in s.splitlines() "
                "if l.startswith(\"NoNewPrivs:\")) == \"1\"'"
            ),
            label="svc-agent-no-new-privs",
            user="svc-agent",
        )
        checks.append("svc-agent-no-new-privs")
        _sandbox_command(
            sandbox,
            (
                "/opt/alk-venv/bin/python -c 'from fi.alk.harness.world.handler_host import run_handler; "
                "from fi.alk.harness.world.runtime import Db, GeneratedWorld; "
                "w = GeneratedWorld(\":memory:\", kind=\"sqlite\"); "
                "out = run_handler("
                "\"def handle(a, d): "
                "s = open(\\\"/proc/self/status\\\").read(); "
                "return {\\\"uid\\\": __import__(\\\"os\\\").getuid(), "
                "\\\"nnp\\\": next((l.split(\\\":\\\", 1)[1].strip() "
                "for l in s.splitlines() if l.startswith(\\\"NoNewPrivs:\\\")), \\\"\\\")}\", "
                "\"probe\", {}, Db(w.store), mode=\"namespace\"); "
                "assert out == {\"uid\": 0, \"nnp\": \"1\"}, out'"
            ),
            label="svc-tools-handler-namespace",
            user="svc-tools",
        )
        checks.append("svc-tools-handler-namespace")

        engine_checks = {
            "postgres": _postgres_check,
            "redis": _redis_check,
            "rabbitmq": _rabbitmq_check,
        }
        for engine, declaration in sorted(catalog["engines"].items()):
            version = str((declaration or {}).get("version") or "")
            if not version:
                raise RuntimeError(f"catalog engine {engine!r} has no version")
            _sandbox_command(
                sandbox,
                engine_checks[engine](version),
                label=f"engine-{engine}-{version}",
                timeout=180,
            )
            checks.append(f"engine-{engine}")

        disk_path = "/tmp/futureagi-certification-disk-capacity-kib"
        _sandbox_command(
            sandbox,
            f"df -Pk /work | awk 'NR == 2 {{print $2}}' > {disk_path}",
            label="disk-capacity",
        )
        disk_output = sandbox.files.read(disk_path, user="svc-control")
        disk_kib = int(str(disk_output).strip())
        disk_gb = disk_kib // (1024 * 1024)
        if disk_kib < required_disk_gb * 1024 * 1024:
            raise RuntimeError(
                f"certification failed [disk-capacity]: {disk_gb} GiB capacity, "
                f"{required_disk_gb} GiB required"
            )
        checks.append("disk-capacity")
        free_disk_kib = _verify_disk_free(
            sandbox, required_free_disk_gb=required_free_disk_gb
        )
        checks.append("disk-free")
        sandbox_id = str(sandbox.sandbox_id)
    finally:
        sandbox.kill()

    time.sleep(2)
    paginator = Sandbox.list(api_key=api_key, limit=100)
    active_ids = {str(item.sandbox_id) for item in paginator.next_items()}
    if sandbox_id in active_ids:
        raise RuntimeError(
            f"certification sandbox {sandbox_id} still exists after kill"
        )
    print(f"CERTIFIED cleanup sandbox={sandbox_id}")
    checks.append("cleanup")
    return CertificationResult(
        sandbox_id=sandbox_id,
        disk_gb=disk_gb,
        checks=tuple(checks),
        free_disk_kib=free_disk_kib,
    )


def certify_template_with_retries(
    *,
    attempts: int,
    **kwargs: Any,
) -> CertificationResult:
    from e2b import TimeoutException

    if attempts < 1:
        raise SystemExit("--certification-attempts must be at least 1")
    for attempt in range(1, attempts + 1):
        try:
            return certify_template(**kwargs)
        except TimeoutException:
            if attempt == attempts:
                raise
            delay = attempt * 5
            print(
                f"E2B certification transport timed out on attempt {attempt}/{attempts}; "
                f"retrying with a fresh sandbox in {delay}s",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(delay)
    raise AssertionError("unreachable")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument(
        "--image-repository",
        default=os.environ.get("ALK_E2B_IMAGE_REPOSITORY", DEFAULT_IMAGE_REPOSITORY),
    )
    parser.add_argument("--image-tag")
    parser.add_argument(
        "--image-reference",
        help="Existing immutable image@sha256 reference; skips Docker build/push",
    )
    parser.add_argument(
        "--template-reference",
        help="Existing immutable template-name:build-id; skips E2B template build",
    )
    parser.add_argument(
        "--expected-build-id",
        help=(
            "Exact /opt/alk/build-id value required during certification "
            "(required with --image-reference or --template-reference; defaults to "
            "the built image revision when building from this checkout)"
        ),
    )
    parser.add_argument(
        "--template-name",
        default=None,
        help="E2B template name (defaults to E2B_TEMPLATE_NAME / alk-hosted-production)",
    )
    parser.add_argument(
        "--template-alias", default=os.environ.get("E2B_TEMPLATE_ALIAS")
    )
    parser.add_argument("--cpu-count", type=int, default=DEFAULT_CPU_COUNT)
    parser.add_argument("--memory-mb", type=int, default=DEFAULT_MEMORY_MB)
    parser.add_argument("--required-disk-gb", type=int, default=DEFAULT_DISK_GB)
    parser.add_argument(
        "--required-free-disk-gb",
        type=int,
        default=DEFAULT_REQUIRED_FREE_DISK_GB,
    )
    parser.add_argument(
        "--certification-ttl-seconds",
        type=int,
        default=DEFAULT_CERTIFICATION_TTL_SECONDS,
    )
    parser.add_argument("--certification-attempts", type=int, default=3)
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--allow-dirty", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--output",
        type=Path,
        help="Release JSON path (default: dist/e2b-template-<git-sha>.json)",
    )
    return parser


def main() -> int:
    args = _parser().parse_args()
    repo = Path(__file__).resolve().parent.parent
    dockerfile = repo / "Dockerfile.hosted"
    catalog_path = repo / "hosted-snapshot" / "catalog.json"
    if not dockerfile.is_file():
        raise SystemExit(f"missing {dockerfile}")
    template_name_arg = args.template_name or os.environ.get(
        "E2B_TEMPLATE_NAME", DEFAULT_TEMPLATE_NAME
    )
    catalog = _load_catalog(catalog_path)
    if args.env_file:
        _load_selected_env(args.env_file.expanduser().resolve())
    source_revision = _git(repo, "rev-parse", "HEAD")
    dirty = _assert_clean_checkout(repo, allow_dirty=args.allow_dirty)
    # Set only when this run builds the image: a given image or template keeps its own.
    image_revision: str | None = None
    expected_build_id = _resolve_expected_build_id(
        expected_build_id=args.expected_build_id,
        image_reference=args.image_reference,
        template_reference=args.template_reference,
        default_build_id=_image_revision(source_revision, dirty=dirty),
    )
    image_tag = args.image_tag or source_revision

    print(f"ALK_SOURCE_REVISION={source_revision}")
    print(f"EXPECTED_BUILD_ID={expected_build_id}")
    print(f"DOCKERFILE={dockerfile}")
    print(f"CATALOG={catalog_path}")
    print(f"IMAGE_REPOSITORY={args.image_repository}")
    print(f"IMAGE_TAG={image_tag}")
    print(f"E2B_TEMPLATE_NAME={template_name_arg}")
    print(f"E2B_CPU_COUNT={args.cpu_count}")
    print(f"E2B_MEMORY_MB={args.memory_mb}")
    print(f"REQUIRED_DISK_GB={args.required_disk_gb}")
    print(f"REQUIRED_FREE_DISK_GB={args.required_free_disk_gb}")

    if args.dry_run:
        print("DRY_RUN ok: validated checkout, Dockerfile, catalog, and release inputs")
        return 0

    api_key = os.environ.get("E2B_API_KEY", "").strip()
    if not api_key:
        raise SystemExit("E2B_API_KEY is required (or use --env-file)")

    if args.image_reference:
        if not re.fullmatch(r".+@sha256:[0-9a-f]{64}", args.image_reference):
            raise SystemExit(
                "--image-reference must be immutable image@sha256:<64 hex>"
            )
        image_reference = args.image_reference
        image_tag_value = ""
        image_digest = args.image_reference.rsplit("@", 1)[1]
    elif args.template_reference:
        image_reference = ""
        image_tag_value = ""
        image_digest = ""
    else:
        image_revision = _image_revision(source_revision, dirty=dirty)
        image = build_and_push_image(
            repo=repo,
            repository=args.image_repository,
            image_tag=image_tag,
            source_revision=image_revision,
            no_cache=args.no_cache,
        )
        image_reference = image.reference
        image_tag_value = image.tag
        image_digest = image.digest

    if args.template_reference:
        matched = re.fullmatch(
            r"(?P<name>[^:]+):(?P<build_id>[0-9a-f]{8}-[0-9a-f]{4}-"
            r"[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
            args.template_reference,
        )
        if matched is None:
            raise SystemExit(
                "--template-reference must be immutable template-name:<build UUID>"
            )
        template_reference = args.template_reference
        template_name = matched.group("name")
        template_build_id = matched.group("build_id")
        template_alias = ""
    else:
        build, template_reference = publish_e2b_template(
            image_reference=image_reference,
            template_name=template_name_arg,
            template_alias=args.template_alias,
            cpu_count=args.cpu_count,
            memory_mb=args.memory_mb,
            source_revision=source_revision,
            image_revision=image_revision,
            api_key=api_key,
            skip_cache=args.no_cache,
        )
        template_name = build.name
        template_build_id = build.build_id
        template_alias = build.alias
    certification = certify_template_with_retries(
        attempts=args.certification_attempts,
        reference=template_reference,
        catalog=catalog,
        catalog_path=catalog_path,
        api_key=api_key,
        ttl_seconds=args.certification_ttl_seconds,
        required_disk_gb=args.required_disk_gb,
        expected_build_id=expected_build_id,
        required_free_disk_gb=args.required_free_disk_gb,
    )

    output = args.output or repo / "dist" / f"e2b-template-{source_revision}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    release = {
        "schema_version": "futureagi.e2b-template-release.v1",
        "alk_source_revision": source_revision,
        "expected_build_id": expected_build_id,
        "image_tag": image_tag_value,
        "image_digest": image_digest,
        "image_reference": image_reference,
        "template_name": template_name,
        "template_alias": template_alias,
        "template_build_id": template_build_id,
        "template_reference": template_reference,
        "cpu_count": args.cpu_count,
        "memory_mb": args.memory_mb,
        "verified_disk_gb": certification.disk_gb,
        "verified_free_disk_kib": certification.free_disk_kib,
        "catalog_sha256": hashlib.sha256(catalog_path.read_bytes()).hexdigest(),
        "certification_checks": list(certification.checks),
        "certification_sandbox_id": certification.sandbox_id,
    }
    output.write_text(
        json.dumps(release, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    print("---")
    print(f"ALK_E2B_TEMPLATE_REFERENCE={template_reference}")
    print(f"ALK_E2B_TEMPLATE_BUILD_ID={template_build_id}")
    print(f"ALK_E2B_TEMPLATE_CPU_UNITS={args.cpu_count}")
    print(f"ALK_E2B_TEMPLATE_MEMORY_MB={args.memory_mb}")
    print(f"ALK_E2B_TEMPLATE_DISK_GB={certification.disk_gb}")
    print("ALK_E2B_MAX_TTL_SECONDS=<SET_TO_E2B_PLAN_LIMIT>")
    print(f"RELEASE_METADATA={output}")
    print("---")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except subprocess.CalledProcessError as exc:
        raise SystemExit(exc.returncode) from exc
