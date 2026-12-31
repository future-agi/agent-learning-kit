"""Phase 2 E2B / Docker template, P2-A template identity, and P2-N vendor asset tests."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
CLEAN_SHA = "0123456789abcdef0123456789abcdef01234567"
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


@pytest.fixture
def script():
    path = ROOT / "scripts" / "e2b-template.py"
    spec = importlib.util.spec_from_file_location("e2b_template_phase2_script", path)
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = loaded
    try:
        spec.loader.exec_module(loaded)
        yield loaded
    finally:
        sys.modules.pop(spec.name, None)


class _FakeSandbox:
    def __init__(
        self,
        *,
        failing_substrings: tuple[str, ...] = (),
        sandbox_id: str = "sbx-phase2-test",
    ) -> None:
        self.sandbox_id = sandbox_id
        self.killed = False
        self._failing_substrings = failing_substrings
        self.ran: list[tuple[str, str]] = []
        self.commands = SimpleNamespace(run=self._run_cmd)

    def _run_cmd(self, command: str, *, user: str = "svc-control", timeout: int = 120):
        del timeout
        self.ran.append((user, command))
        for bad in self._failing_substrings:
            if bad in command:
                return SimpleNamespace(exit_code=1, stdout="", stderr=f"failed: {bad}")
        return SimpleNamespace(exit_code=0, stdout="ok\n", stderr="")

    def kill(self) -> None:
        self.killed = True


# ---------------------------------------------------------------------------
# P2-A: Running Template Identity Producer (Dockerfile.hosted, Dockerfile.lean4, e2b-template.py)
# ---------------------------------------------------------------------------


def _parse_dockerfile_run_blocks(dockerfile_text: str) -> list[str]:
    """Return logical RUN command strings with backslash line-continuations joined."""
    blocks: list[str] = []
    lines = dockerfile_text.splitlines()
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if stripped.startswith("RUN "):
            parts = [stripped[4:].rstrip("\\").rstrip()]
            while lines[i].rstrip().endswith("\\") and i + 1 < len(lines):
                i += 1
                parts.append(lines[i].strip().rstrip("\\").rstrip())
            blocks.append(" ".join(p for p in parts if p))
        i += 1
    return blocks


def test_p2a_template_identity_in_both_dockerfiles_and_script(script) -> None:
    hosted_df = (ROOT / "Dockerfile.hosted").read_text(encoding="utf-8")
    lean4_df = (ROOT / "docker" / "Dockerfile.lean4").read_text(encoding="utf-8")

    # Exact line match prevents mutations like ARG ALK_TEMPLATE_NAME=alk-hostedX
    assert re.search(r"^ARG ALK_TEMPLATE_NAME=alk-hosted\s*$", hosted_df, re.MULTILINE) is not None
    assert re.search(r"^ENV ALK_HOSTED_TEMPLATE_NAME=\$\{ALK_TEMPLATE_NAME\}\s*$", hosted_df, re.MULTILINE) is not None
    assert "/opt/alk/template-name" in hosted_df
    readonly_alk = re.search(r"chmod -R a-w /opt/alk(?:\s|$)", hosted_df)
    assert readonly_alk is not None
    assert hosted_df.index("/opt/alk/template-name") < readonly_alk.start()

    assert re.search(r"^ARG ALK_TEMPLATE_NAME=alk-lean4-mathlib\s*$", lean4_df, re.MULTILINE) is not None
    assert re.search(r"^ENV ALK_HOSTED_TEMPLATE_NAME=\$\{ALK_TEMPLATE_NAME\}\s*$", lean4_df, re.MULTILINE) is not None
    assert "/opt/alk/template-name" in lean4_df

    assert script.HOSTED_RUNTIME_ENV["ALK_HOSTED_TEMPLATE_NAME"] == "alk-hosted"
    assert script.LEAN4_RUNTIME_ENV["ALK_HOSTED_TEMPLATE_NAME"] == "alk-lean4-mathlib"
    assert "alk-hosted" in script._write_template_name_command("alk-hosted")
    assert "/opt/alk/template-name" in script._write_template_name_command("alk-hosted")
    assert "alk-lean4-mathlib" in script._write_template_name_command("alk-lean4-mathlib")


@pytest.mark.parametrize(
    ("profile", "expected_identity", "expected_workdir"),
    [
        ("hosted", "alk-hosted", "/work"),
        ("lean4", "alk-lean4-mathlib", "/workspace"),
    ],
)
def test_publish_e2b_template_writes_profile_template_name(
    script, monkeypatch, profile: str, expected_identity: str, expected_workdir: str
) -> None:
    steps: list[tuple[str, object]] = []

    class Template:
        def from_image(self, image, **kwargs):
            steps.append(("from_image", image))
            return self

        def set_envs(self, envs):
            steps.append(("set_envs", dict(envs)))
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
            return SimpleNamespace(
                name=kwargs["name"],
                build_id="12345678-1234-1234-1234-1234567890ab",
                alias=kwargs.get("alias") or "",
            )

    monkeypatch.setitem(sys.modules, "e2b", SimpleNamespace(Template=Template))
    script.publish_e2b_template(
        image_reference="futureagi/test@sha256:" + "a" * 64,
        image_revision=CLEAN_SHA,
        source_revision=CLEAN_SHA,
        template_name=expected_identity,
        template_alias=None,
        cpu_count=4,
        memory_mb=8192,
        skip_cache=False,
        api_key="test-key",
        profile=profile,
    )
    step_map = dict(steps)
    envs = step_map["set_envs"]
    assert isinstance(envs, dict)
    assert envs["ALK_HOSTED_TEMPLATE_NAME"] == expected_identity
    run_cmd, run_user = step_map["run_cmd"]
    assert run_user == "root"
    assert "/opt/alk/template-name" in run_cmd
    assert expected_identity in run_cmd
    assert step_map["set_workdir"] == expected_workdir


# ---------------------------------------------------------------------------
# P2-N: Build-time pinned vendor JS & OFL-1.1 fonts (zero committed binaries)
# ---------------------------------------------------------------------------


def test_p2n_pinned_sha256_assets_and_dockerfile_parity(script) -> None:
    hosted_df = (ROOT / "Dockerfile.hosted").read_text(encoding="utf-8")

    # Watercolour vendor assets (p5.js 2.3.2 LGPL-2.1 + p5.brush 2.2.1 MIT)
    assert set(script.WATERCOLOUR_VENDOR_ASSETS) == {
        "p5.min.js",
        "p5.LICENSE.txt",
        "p5.brush.js",
        "p5.brush.LICENSE.md",
    }
    for name, spec in script.WATERCOLOUR_VENDOR_ASSETS.items():
        assert spec["url"].startswith("https://"), f"non-HTTPS url for {name}"
        assert HEX64_RE.fullmatch(spec["sha256"]), f"invalid sha256 for {name}: {spec['sha256']!r}"
        assert spec["spdx"] in {"LGPL-2.1-or-later", "MIT"}
        assert spec["url"] in hosted_df, f"missing URL in Dockerfile.hosted: {spec['url']}"
        assert spec["sha256"] in hosted_df, f"missing SHA-256 in Dockerfile.hosted: {spec['sha256']}"

    assert "ENV ALK_WATERCOLOUR_VENDOR_DIR=/opt/watercolour-vendor" in hosted_df
    assert "/opt/watercolour-vendor/licenses.json" in hosted_df
    assert "LGPL-2.1" in hosted_df and "/opt/alk/NOTICE" in hosted_df
    assert "p5.js v2.3.2" in hosted_df

    # DesignWorld 4 OFL-1.1 font families
    assert tuple(script.DESIGNWORLD_OFL_FONT_FAMILIES) == (
        "Inter",
        "Source Serif 4",
        "JetBrains Mono",
        "Noto Sans",
    )
    for fam, fspec in script.DESIGNWORLD_OFL_FONT_FAMILIES.items():
        assert fspec["spdx"] == "OFL-1.1"
        assert fspec["license_file"] in script.DESIGNWORLD_OFL_FONT_ASSETS
        fam_fonts = [
            rel
            for rel, meta in script.DESIGNWORLD_OFL_FONT_ASSETS.items()
            if meta["family"] == fam and rel.endswith((".ttf", ".woff2"))
        ]
        assert len(fam_fonts) >= 2, f"expected >=2 font files for {fam}, got {fam_fonts}"

    for rel, spec in script.DESIGNWORLD_OFL_FONT_ASSETS.items():
        assert spec["url"].startswith("https://"), f"non-HTTPS url for {rel}"
        assert HEX64_RE.fullmatch(spec["sha256"]), f"invalid sha256 for {rel}: {spec['sha256']!r}"
        assert spec["spdx"] == "OFL-1.1"
        assert spec["url"] in hosted_df, f"missing URL in Dockerfile.hosted: {spec['url']}"
        assert spec["sha256"] in hosted_df, f"missing SHA-256 in Dockerfile.hosted: {spec['sha256']}"

    assert "ENV ALK_DESIGNWORLD_FONTS_DIR=/opt/designworld-fonts" in hosted_df
    assert "/opt/designworld-fonts/licenses.json" in hosted_df
    assert "fc-cache -f /opt/designworld-fonts" in hosted_df

    # P2-11: Structural verification that BOTH vendor fetch RUN blocks chain sha256sum -c -
    # with `&&` (no `|| true`, no `;` bypass) and check every single downloaded file.
    run_blocks = _parse_dockerfile_run_blocks(hosted_df)
    wc_blocks = [
        b for b in run_blocks if "curl " in b and "/opt/watercolour-vendor/p5.min.js" in b
    ]
    dw_blocks = [
        b for b in run_blocks if "curl " in b and "/opt/designworld-fonts/inter/Inter-Variable.ttf" in b
    ]
    assert len(wc_blocks) == 1, f"expected 1 watercolour-vendor RUN block, got {len(wc_blocks)}"
    assert len(dw_blocks) == 1, f"expected 1 designworld-fonts RUN block, got {len(dw_blocks)}"

    for label, block, expected_pairs in (
        (
            "watercolour-vendor",
            wc_blocks[0],
            [
                (spec["sha256"], f"/opt/watercolour-vendor/{name}")
                for name, spec in script.WATERCOLOUR_VENDOR_ASSETS.items()
            ],
        ),
        (
            "designworld-fonts",
            dw_blocks[0],
            [
                (spec["sha256"], f"/opt/designworld-fonts/{rel}")
                for rel, spec in script.DESIGNWORLD_OFL_FONT_ASSETS.items()
            ],
        ),
    ):
        assert "|| true" not in block and "|| :" not in block, (
            f"{label} RUN block must not swallow errors with || true"
        )
        m = re.search(
            r"&&\s*printf\s+'%s\\n'\s+(?P<entries>.+?)\s*\|\s*sha256sum\s+-c\s+-\s*&&",
            block,
        )
        assert m is not None, (
            f"{label} RUN block must structurally chain `&& printf ... | sha256sum -c - &&`"
        )
        sha_section = m.group("entries")
        for digest, dest_path in expected_pairs:
            assert f"'{digest}  {dest_path}'" in sha_section, (
                f"{label} sha256sum -c - section missing {digest}  {dest_path}"
            )


def test_zero_committed_font_or_watercolour_vendor_binaries() -> None:
    proc = subprocess.run(
        ["git", "ls-files"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    tracked = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    forbidden_exts = (".ttf", ".otf", ".woff", ".woff2")
    forbidden_names = {"p5.min.js", "p5.brush.js"}
    bad = [
        p
        for p in tracked
        if Path(p).suffix.lower() in forbidden_exts or Path(p).name in forbidden_names
    ]
    assert bad == [], f"forbidden committed binary font or vendor JS files: {bad}"


def test_dockerfile_hosted_keeps_claude_code_opt_out_and_excludes_or_solvers() -> None:
    hosted_df = (ROOT / "Dockerfile.hosted").read_text(encoding="utf-8")
    lower = hosted_df.lower()
    assert "ARG ALK_INCLUDE_PROPRIETARY_CLAUDE_CODE=0" in hosted_df
    # Hosted ClaudeBackend requires claude_agent_sdk/_bundled/claude; never strip it.
    assert "rm -rf /opt/alk-venv/lib/python*/site-packages/claude_agent_sdk/_bundled" not in hosted_df
    assert 'pathlib.Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"' in hosted_df
    assert "find / -xdev -type f -name 'claude'" not in hosted_df
    assert "find /opt/cli-harnesses -type f -name 'claude' -perm /111" in hosted_df
    assert "ortools" not in lower
    assert "highspy" not in lower


def test_dockerfile_hosted_bundled_claude_cli_check_is_unconditional_and_never_deleted() -> (
    None
):
    hosted_df = (ROOT / "Dockerfile.hosted").read_text(encoding="utf-8")
    joined = re.sub(r"\\\n", " ", hosted_df)  # Docker line continuations
    runs = [
        (idx, line.strip())
        for idx, line in enumerate(joined.splitlines())
        if line.lstrip().startswith("RUN ")
    ]

    # 1. A RUN step at or after the dependency install verifies claude_agent_sdk/_bundled/claude.
    install_run = next(
        ((idx, run) for idx, run in runs if "uv pip install" in run), None
    )
    assert install_run is not None, (
        "Dockerfile.hosted must contain a `uv pip install` RUN step"
    )
    install_run_idx, _ = install_run

    def _split_and_steps(run_line: str) -> list[str]:
        body = re.sub(r"^RUN\s+(?:--\S+\s+)*", "", run_line)
        return [part.strip() for part in body.split("&&")]

    def _is_bundled_check(step: str) -> bool:
        return "claude_agent_sdk" in step and "_bundled" in step and "claude" in step

    check_match = next(
        (
            (run_idx, run, step_idx, steps, step)
            for run_idx, run in runs
            for steps in (_split_and_steps(run),)
            for step_idx, step in enumerate(steps)
            if _is_bundled_check(step)
        ),
        None,
    )
    assert check_match is not None, (
        "Dockerfile.hosted must verify claude_agent_sdk/_bundled/claude in a RUN step"
    )
    check_run_idx, check_run, check_step_idx, check_steps, check_step = check_match
    assert check_run_idx >= install_run_idx, (
        "bundled claude CLI check RUN must occur at or after the dependency install RUN"
    )
    if check_run_idx == install_run_idx:
        assert any("uv pip install" in s for s in check_steps[:check_step_idx]), (
            "bundled claude CLI check must run after `uv pip install` within the same RUN"
        )
    assert "os.X_OK" in check_step, (
        f"bundled claude CLI check must verify executability (os.X_OK): {check_step}"
    )

    # 2. The check step is unconditional (no if/fi wrapper, no `[ ... ] &&` guard, not gated by the opt-in ARG).
    assert "ALK_INCLUDE_PROPRIETARY_CLAUDE_CODE" not in check_step, (
        f"bundled claude CLI check must not be gated by ALK_INCLUDE_PROPRIETARY_CLAUDE_CODE: {check_step}"
    )
    prefix = check_run[: check_run.index(check_step)]
    assert len(re.findall(r"\bif\b", prefix)) == len(re.findall(r"\bfi\b", prefix)), (
        f"bundled claude CLI check must not be wrapped inside an if/fi block: {check_run}"
    )
    if check_step_idx > 0:
        prev_step = check_steps[check_step_idx - 1]
        assert not re.match(r"^(?:\[|\[\[|test\b)", prev_step), (
            f"bundled claude CLI check must not be guarded by a shell test conditional: {prev_step}"
        )

    # 3. The check step cannot silently pass (plain python -c without -O / PYTHONOPTIMIZE, no `||` or `;` tail).
    assert re.match(r"^(?:\S*/)?python(?:\d+(?:\.\d+)*)?\s+-c\s+'", check_step), (
        f"bundled claude CLI check must invoke plain `python -c '...'` without -O or shell wrappers: {check_step}"
    )
    assert check_step.rstrip().endswith("'"), (
        f"bundled claude CLI check must end the shell command with no trailing `||` or `;`: {check_step}"
    )
    assert "||" not in check_step, (
        f"bundled claude CLI check itself must not have a `||` fallback: {check_step}"
    )
    assert not re.search(
        r"^\s*(?:ENV|ARG)\b.*\bPYTHONOPTIMIZE\b", joined, re.MULTILINE
    ), (
        "Dockerfile.hosted must not set ENV or ARG PYTHONOPTIMIZE (strips Python assert checks)"
    )
    assert "PYTHONOPTIMIZE" not in check_run, (
        f"bundled claude CLI check RUN must not set PYTHONOPTIMIZE: {check_run}"
    )

    # 4. No RUN step deletes, uninstalls, moves, or de-executable-chmods claude_agent_sdk/_bundled.
    removes = re.compile(r"\brm\b|-delete\b|rmtree|unlink|\buninstall\b|\bmv\b|a-x")
    targets_bundled_sdk = re.compile(
        r"_bundled|claude[-_]agent[-_]sdk|site-packages\S*claude", re.IGNORECASE
    )
    for _idx, run in runs:
        for step in re.split(r"&&|;", run):
            if removes.search(step):
                assert not targets_bundled_sdk.search(step), (
                    f"Dockerfile.hosted must never remove or disable claude_agent_sdk/_bundled: {step.strip()}"
                )
                assert not (
                    re.search(r"\bfind\s+/(?:\s|-xdev\b)", step)
                    and "claude" in step.lower()
                ), (
                    f"Dockerfile.hosted must not delete `claude` across `/`: {step.strip()}"
                )


# ---------------------------------------------------------------------------
# CLI --profile {hosted,lean4} & Lean 4 certification checks
# ---------------------------------------------------------------------------


def test_cli_profile_parsing_and_lean4_dry_run(script) -> None:
    parser = script._parser()
    assert parser.parse_args([]).profile == "hosted"
    assert parser.parse_args(["--profile", "lean4"]).profile == "lean4"
    with pytest.raises(SystemExit):
        parser.parse_args(["--profile", "unknown-profile"])

    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "e2b-template.py"),
            "--profile",
            "lean4",
            "--dry-run",
            "--allow-dirty",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "E2B_TEMPLATE_PROFILE=lean4" in proc.stdout
    assert "ALK_TEMPLATE_IDENTITY=alk-lean4-mathlib" in proc.stdout
    assert "docker/Dockerfile.lean4" in proc.stdout
    assert "DRY_RUN ok" in proc.stdout


def test_lean4_four_certification_checks_match_dockerfile_and_execute(
    script, monkeypatch
) -> None:
    lean4_df = (ROOT / "docker" / "Dockerfile.lean4").read_text(encoding="utf-8")
    assert f"ARG LEAN_TOOLCHAIN={script.LEAN4_TOOLCHAIN}" in lean4_df
    assert f"ARG MATHLIB_REV={script.LEAN4_MATHLIB_REV}" in lean4_df
    assert f"ARG COMPARATOR_REV={script.LEAN4_COMPARATOR_REV}" in lean4_df

    checks = dict(script._lean4_checks())
    assert tuple(checks) == script.PHASE2_LEAN4_CERT_CHECKS
    assert script.LEAN4_TOOLCHAIN in checks["lean-toolchain-version"]
    assert script.LEAN4_MATHLIB_REV in checks["mathlib-rev"]
    assert "lake env comparator --help" in checks["comparator-builds"]
    assert "/opt/openai-math/OAI" in checks["no-oai-reference-proofs"]
    assert "/opt/alk/template-name" in checks["no-oai-reference-proofs"]
    assert "alk-lean4-mathlib" in checks["no-oai-reference-proofs"]

    fake = _FakeSandbox()

    class _FakeSandboxCls:
        @staticmethod
        def create(**kwargs):
            assert kwargs["allow_internet_access"] is False
            return fake

        @staticmethod
        def list(**kwargs):
            return SimpleNamespace(next_items=lambda: [])

    monkeypatch.setitem(sys.modules, "e2b", SimpleNamespace(Sandbox=_FakeSandboxCls))
    monkeypatch.setattr(script.time, "sleep", lambda _: None)

    result = script.certify_lean4_template(
        reference="alk-lean4-mathlib:12345678-1234-1234-1234-1234567890ab",
        api_key="test-key",
        ttl_seconds=300,
    )
    assert fake.killed is True
    for label in script.PHASE2_LEAN4_CERT_CHECKS:
        assert label in result.checks
    assert "cleanup" in result.checks

    # Failing any Lean 4 check must raise loudly and still kill the sandbox.
    broken = _FakeSandbox(failing_substrings=("/opt/openai-math/OAI",))

    class _BrokenSandboxCls:
        @staticmethod
        def create(**kwargs):
            return broken

    monkeypatch.setitem(sys.modules, "e2b", SimpleNamespace(Sandbox=_BrokenSandboxCls))
    with pytest.raises(RuntimeError, match="no-oai-reference-proofs"):
        script.certify_lean4_template(
            reference="alk-lean4-mathlib:12345678-1234-1234-1234-1234567890ab",
            api_key="test-key",
            ttl_seconds=300,
        )
    assert broken.killed is True


# ---------------------------------------------------------------------------
# 6 new Phase 2 hosted certification checks
# ---------------------------------------------------------------------------


def test_all_six_phase2_hosted_certification_checks_wired_and_accurate(script) -> None:
    catalog = json.loads((ROOT / "hosted-snapshot" / "catalog.json").read_text(encoding="utf-8"))
    checks = dict(script._base_checks(catalog))

    assert "template-name-file" in checks
    tn_cmd = checks["template-name-file"]
    assert "/opt/alk/template-name" in tn_cmd
    assert 'tr -d "\\r\\n" < /opt/alk/template-name' in tn_cmd
    assert '"alk-hosted"' in tn_cmd

    # P2-11: Verify certify_template actually calls _verify_agent_uid_distinct (not dead code)
    import inspect

    cert_src = inspect.getsource(script.certify_template)
    assert re.search(r"^\s*_verify_agent_uid_distinct\(sandbox\)\s*$", cert_src, re.MULTILINE) is not None
    assert '"agent-uid-distinct"' in cert_src

    # 1. watercolour-vendor-licenses
    assert "watercolour-vendor-licenses" in checks
    wc_cmd = checks["watercolour-vendor-licenses"]
    assert "/opt/watercolour-vendor" in wc_cmd
    assert "licenses.json" in wc_cmd
    assert "/opt/alk/NOTICE" in wc_cmd
    assert "LGPL-2.1" in wc_cmd

    # 2. designworld-fonts-ofl
    assert "designworld-fonts-ofl" in checks
    dw_cmd = checks["designworld-fonts-ofl"]
    assert "/opt/designworld-fonts" in dw_cmd
    assert "OFL-1.1" in dw_cmd
    assert "SIL OPEN FONT LICENSE" in dw_cmd
    for fam in ("Inter", "Source Serif 4", "JetBrains Mono", "Noto Sans"):
        assert fam in dw_cmd

    # 3. watercolour-render
    assert "watercolour-render" in checks
    wr_cmd = checks["watercolour-render"]
    assert "good_painting.js" in wr_cmd
    assert "SketchRenderer" in wr_cmd
    assert "0.005" in wr_cmd
    assert "finished is True" in wr_cmd
    assert "90.0" in wr_cmd

    # 4. notebook-kernel
    assert "notebook-kernel" in checks
    nb_cmd = checks["notebook-kernel"]
    assert "KernelManager" in nb_cmd
    assert "print(1+1)" in nb_cmd
    assert "e2b_code_interpreter" in nb_cmd
    assert "shutdown_kernel" in nb_cmd

    # 6. no-ortools-no-highspy
    assert "no-ortools-no-highspy" in checks
    no_or_cmd = checks["no-ortools-no-highspy"]
    assert "ortools" in no_or_cmd
    assert "highspy" in no_or_cmd

    # 5. agent-uid-distinct (cross-UID svc-control -> svc-agent-0)
    fake = _FakeSandbox()
    script._verify_agent_uid_distinct(fake)
    assert len(fake.ran) == 3
    setup_user, setup_cmd = fake.ran[0]
    agent_user, agent_cmd = fake.ran[1]
    cleanup_user, cleanup_cmd = fake.ran[2]
    assert setup_user == "svc-control"
    assert "id -u svc-agent-0" in setup_cmd and "2100" in setup_cmd
    assert "/opt/alk/template-name" in setup_cmd and "0700" in setup_cmd
    assert agent_user == "svc-agent-0"
    assert "2100" in agent_cmd
    assert "set_no_new_privs" in agent_cmd
    assert "NoNewPrivs:" in agent_cmd
    assert "/opt/alk/template-name" in agent_cmd
    assert "secret.txt" in agent_cmd
    assert cleanup_user == "svc-control" and "rm -rf" in cleanup_cmd

    # Ensure cleanup still executes even when svc-agent-0 check fails.
    broken = _FakeSandbox(failing_substrings=("NoNewPrivs:",))
    with pytest.raises(RuntimeError, match="agent-uid-distinct"):
        script._verify_agent_uid_distinct(broken)
    assert len(broken.ran) == 3
    assert broken.ran[2][0] == "svc-control" and "rm -rf" in broken.ran[2][1]


def test_watercolour_and_designworld_license_check_scripts_catch_tampering(
    script, tmp_path: Path
) -> None:
    """Execute the actual Python verification bodies against synthetic vendor/font trees."""
    catalog = json.loads((ROOT / "hosted-snapshot" / "catalog.json").read_text(encoding="utf-8"))
    checks = dict(script._base_checks(catalog))

    def _extract_py(cmd: str) -> str:
        body = cmd.split("<<'PY'\n", 1)[1]
        return body.rsplit("\nPY", 1)[0]

    # --- Watercolour check positive + tamper failure ---
    wc_dir = tmp_path / "watercolour-vendor"
    wc_dir.mkdir()
    wc_manifest_files: dict[str, dict[str, str]] = {}
    wc_overrides: dict[str, dict[str, str]] = {}
    for name, spec in script.WATERCOLOUR_VENDOR_ASSETS.items():
        payload = f"// synthetic {name}\n".encode("utf-8")
        (wc_dir / name).write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        wc_manifest_files[name] = {**spec, "sha256": digest}
        wc_overrides[name] = {**spec, "sha256": digest}
    (wc_dir / "licenses.json").write_text(
        json.dumps({"files": wc_manifest_files}), encoding="utf-8"
    )
    notice = tmp_path / "NOTICE"
    notice.write_text(
        "ALK NOTICE\n" + script.WATERCOLOUR_LGPL_SOURCE_OFFER + "\n", encoding="utf-8"
    )

    wc_py = (
        _extract_py(checks["watercolour-vendor-licenses"])
        .replace(repr(script.WATERCOLOUR_VENDOR_DIR), repr(str(wc_dir)))
        .replace(repr(script.ALK_NOTICE_PATH), repr(str(notice)))
        .replace(
            repr(json.dumps(script.WATERCOLOUR_VENDOR_ASSETS, sort_keys=True)),
            repr(json.dumps(wc_overrides, sort_keys=True)),
        )
    )
    ok = subprocess.run([sys.executable, "-c", wc_py], capture_output=True, text=True, check=False)
    assert ok.returncode == 0, ok.stderr

    # Tampering with p5.min.js must fail SHA-256 verification.
    (wc_dir / "p5.min.js").write_bytes(b"tampered")
    bad = subprocess.run([sys.executable, "-c", wc_py], capture_output=True, text=True, check=False)
    assert bad.returncode != 0

    # --- DesignWorld OFL check positive + undeclared non-OFL font failure ---
    dw_dir = tmp_path / "designworld-fonts"
    dw_manifest_files: dict[str, dict[str, str]] = {}
    dw_overrides: dict[str, dict[str, str]] = {}
    for rel, spec in script.DESIGNWORLD_OFL_FONT_ASSETS.items():
        path = dw_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = (
            b"SIL OPEN FONT LICENSE Version 1.1\n"
            if rel.endswith("OFL.txt")
            else b"\x00\x01\x00\x00synthetic-ttf"
        )
        path.write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        dw_manifest_files[rel] = {**spec, "sha256": digest}
        dw_overrides[rel] = {**spec, "sha256": digest}
    (dw_dir / "licenses.json").write_text(
        json.dumps(
            {
                "spdx": "OFL-1.1",
                "families": script.DESIGNWORLD_OFL_FONT_FAMILIES,
                "files": dw_manifest_files,
            }
        ),
        encoding="utf-8",
    )

    dw_py = (
        _extract_py(checks["designworld-fonts-ofl"])
        .replace(repr(script.DESIGNWORLD_FONTS_DIR), repr(str(dw_dir)))
        .replace(
            repr(json.dumps(script.DESIGNWORLD_OFL_FONT_ASSETS, sort_keys=True)),
            repr(json.dumps(dw_overrides, sort_keys=True)),
        )
    )
    ok_dw = subprocess.run(
        [sys.executable, "-c", dw_py], capture_output=True, text=True, check=False
    )
    assert ok_dw.returncode == 0, ok_dw.stderr

    # Dropping an undeclared non-OFL font under /opt/designworld-fonts must fail.
    (dw_dir / "inter" / "Proprietary-Bold.ttf").write_bytes(b"\x00\x01\x00\x00bad")
    bad_dw = subprocess.run(
        [sys.executable, "-c", dw_py], capture_output=True, text=True, check=False
    )
    assert bad_dw.returncode != 0
    assert "non-OFL" in bad_dw.stderr


# ---------------------------------------------------------------------------
# pyproject.toml / uv.lock: trainer-sft + zero ortools/highspy in hosted exports
# ---------------------------------------------------------------------------


def test_pyproject_trainer_sft_and_uv_export_frozen_zero_or_solvers() -> None:
    pyproject_text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert (
        'trainer-sft = ["trl==1.19.0; python_version >= \'3.11\'", "datasets>=3"]'
        in pyproject_text
    )
    assert 'bench-or = ["ortools==9.15.6755"]' in pyproject_text

    uv_bin = shutil.which("uv")
    if uv_bin is None:
        pytest.skip("uv binary not on PATH")

    for extra_args in (
        [],
        ["--extra", "port-envs"],
    ):
        proc = subprocess.run(
            [
                uv_bin,
                "export",
                "--frozen",
                "--no-hashes",
                "--no-dev",
                "--no-emit-project",
                *extra_args,
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"uv export {extra_args} failed: {proc.stderr}"
        lower = proc.stdout.lower()
        assert "ortools" not in lower, f"ortools leaked into export {extra_args}"
        assert "highspy" not in lower, f"highspy leaked into export {extra_args}"

    sft = subprocess.run(
        [
            uv_bin,
            "export",
            "--frozen",
            "--no-hashes",
            "--no-dev",
            "--no-emit-project",
            "--extra",
            "trainer-sft",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert sft.returncode == 0, f"uv export --extra trainer-sft failed: {sft.stderr}"
    assert "trl==1.19.0" in sft.stdout
    assert "datasets==" in sft.stdout
