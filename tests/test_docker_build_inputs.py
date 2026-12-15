"""Guard every Docker image that installs this package against missing build inputs.

PR #849 added `[tool.hatch.build.targets.wheel.force-include]` entries under
`examples/`, which broke `Dockerfile.hosted` and `Dockerfile.sandbox` because
`.dockerignore` excluded `examples` and neither Dockerfile copied those files
into `/opt/alk` before `uv pip install .` / `pip install '.[...]'`.

These tests verify:
1. Our `.dockerignore` matcher follows Docker build-context semantics.
2. Every `[tool.hatch.build.targets.wheel.force-include]` source survives
   `.dockerignore` and is copied into every root `Dockerfile*` that installs
   the package before the install `RUN`.
3. Rebuilding the wheel from *only* the `.dockerignore`-filtered `COPY` inputs
   that each Dockerfile places in `WORKDIR` before its install `RUN` succeeds
   and bundles every `force-include` target.
"""

from __future__ import annotations

import os
import posixpath
import re
import shlex
import shutil
import subprocess
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pytest

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib  # type: ignore[no-redef]

REPO_ROOT = Path(__file__).resolve().parents[1]

# Matches package-install commands targeting the local checkout (`.` or `'.[extras]'`),
# stopping at shell command separators (`&&`, `;`, `|`) so later commands cannot false-match.
_PACKAGE_INSTALL_RE = re.compile(
    r"""(?:\buv\s+pip\s+install\b|\bpip(?:3)?\s+install\b)[^;&|\n]*?(?:^|\s)['"]?\.(?:\[[^\]]*\])?['"]?(?:\s|$)""",
    re.MULTILINE,
)


@dataclass(frozen=True)
class _CopyInstruction:
    sources: tuple[str, ...]
    dest: str
    workdir: str


def _docker_pattern_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a Docker `.dockerignore` glob (no leading `!`) to regex.

    Supports root-anchored paths, `*`, `**`, and `?` (not `[...]` character
    classes or backslash escapes).
    """
    cleaned = posixpath.normpath(pattern.strip().lstrip("/"))
    if cleaned == ".":
        return re.compile(r"^$")

    parts: list[str] = ["^"]
    i = 0
    n = len(cleaned)
    while i < n:
        ch = cleaned[i]
        if ch == "*":
            if i + 1 < n and cleaned[i + 1] == "*":
                if i + 2 < n and cleaned[i + 2] == "/":
                    parts.append("(?:.*/)?")
                    i += 3
                else:
                    parts.append(".*")
                    i += 2
            else:
                parts.append("[^/]*")
                i += 1
        elif ch == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(ch))
            i += 1
    parts.append("$")
    return re.compile("".join(parts))


def _parse_dockerignore(text: str) -> list[tuple[bool, re.Pattern[str]]]:
    rules: list[tuple[bool, re.Pattern[str]]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        pattern = line[1:].strip() if negated else line
        if not pattern:
            continue
        rules.append((negated, _docker_pattern_to_regex(pattern)))
    return rules


def _path_and_ancestors(rel_posix: str) -> list[str]:
    cleaned = posixpath.normpath(rel_posix.strip().lstrip("/"))
    if cleaned in ("", "."):
        return []
    segments = cleaned.split("/")
    return ["/".join(segments[:idx]) for idx in range(1, len(segments) + 1)]


def is_ignored_by_dockerignore(
    rel_posix: str,
    rules: list[tuple[bool, re.Pattern[str]]],
) -> bool:
    """Return True if Docker excludes `rel_posix` under `rules` (last match wins).

    Matches Docker / BuildKit semantics:
    - Patterns are anchored at the build-context root (`*` does not cross `/`, `**` does).
    - A rule matching an ancestor directory applies to descendants, while a later
      negated rule matching the path (or a closer ancestor) can re-include it.
    """
    candidates = _path_and_ancestors(rel_posix)
    if not candidates:
        return False
    excluded = False
    for negated, regex in rules:
        if any(regex.match(candidate) for candidate in candidates):
            excluded = not negated
    return excluded


def _logical_dockerfile_lines(text: str) -> list[str]:
    """Join backslash-continued Dockerfile lines and drop comments/blank lines."""
    logical: list[str] = []
    buf: list[str] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not buf and (not stripped or stripped.startswith("#")):
            continue
        if buf and stripped.startswith("#"):
            # BuildKit allows comment lines inside backslash continuations.
            continue
        if stripped.endswith("\\"):
            buf.append(stripped[:-1])
        else:
            buf.append(stripped)
            logical.append(" ".join(part for part in buf if part))
            buf.clear()
    if buf:
        logical.append(" ".join(part for part in buf if part))
    return logical


def _find_package_installing_dockerfiles() -> list[Path]:
    result: list[Path] = []
    for path in sorted(REPO_ROOT.glob("Dockerfile*")):
        if not path.is_file():
            continue
        lines = _logical_dockerfile_lines(path.read_text(encoding="utf-8"))
        for line in lines:
            if line.upper().startswith("RUN ") and _PACKAGE_INSTALL_RE.search(line):
                result.append(path)
                break
    return result


def _copies_before_package_install(
    dockerfile: Path,
) -> tuple[str, list[_CopyInstruction]]:
    """Return `(install_workdir, host_copies)` for instructions preceding package install."""
    lines = _logical_dockerfile_lines(dockerfile.read_text(encoding="utf-8"))
    workdir = "/"
    copies: list[_CopyInstruction] = []

    for line in lines:
        head, _, rest = line.partition(" ")
        keyword = head.upper()
        if keyword == "FROM":
            workdir = "/"
            copies.clear()
            continue
        if keyword == "WORKDIR":
            target = rest.strip().strip('"').strip("'")
            workdir = (
                target
                if target.startswith("/")
                else posixpath.normpath(posixpath.join(workdir, target))
            )
            continue
        if keyword == "RUN" and _PACKAGE_INSTALL_RE.search(line):
            return workdir, copies
        if keyword in ("COPY", "ADD"):
            tokens = shlex.split(rest)
            from_stage = False
            positional: list[str] = []
            for tok in tokens:
                if tok.startswith("--"):
                    if tok.startswith("--from="):
                        from_stage = True
                    continue
                positional.append(tok)
            if from_stage or len(positional) < 2:
                continue
            sources = tuple(posixpath.normpath(s.lstrip("/")) for s in positional[:-1])
            dest = positional[-1]
            copies.append(_CopyInstruction(sources=sources, dest=dest, workdir=workdir))

    raise AssertionError(f"{dockerfile.name} did not contain a package install RUN")


def _wheel_force_include() -> dict[str, str]:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    force_include = (
        data.get("tool", {})
        .get("hatch", {})
        .get("build", {})
        .get("targets", {})
        .get("wheel", {})
        .get("force-include", {})
    )
    return {
        posixpath.normpath(str(src).lstrip("/")): str(dst)
        for src, dst in force_include.items()
    }


def _copy_covers_source(copy_instr: _CopyInstruction, rel_source: str) -> bool:
    for src in copy_instr.sources:
        if src == "." or src == rel_source or rel_source.startswith(f"{src}/"):
            return True
    return False


def _stage_image_context(
    dockerfile: Path,
    rules: list[tuple[bool, re.Pattern[str]]],
    staging_root: Path,
) -> Path:
    """Replicate host `COPY` instructions before package install into `staging_root`."""
    install_workdir, copies = _copies_before_package_install(dockerfile)
    has_negation_rules = any(negated for negated, _ in rules)

    def _resolve_dest(dest: str, workdir: str) -> tuple[Path, bool]:
        is_dir_dest = dest.endswith("/") or dest in (".", "./")
        abs_posix = (
            dest
            if dest.startswith("/")
            else posixpath.normpath(posixpath.join(workdir, dest))
        )
        rel = abs_posix.lstrip("/")
        return staging_root / rel, is_dir_dest

    for instr in copies:
        dest_path, dest_is_dir = _resolve_dest(instr.dest, instr.workdir)
        for src_rel in instr.sources:
            src_abs = REPO_ROOT / src_rel
            if not src_abs.exists():
                raise AssertionError(
                    f"{dockerfile.name} COPY source missing in repo: {src_rel}"
                )
            if src_abs.is_file():
                if is_ignored_by_dockerignore(src_rel, rules):
                    raise AssertionError(
                        f"{dockerfile.name} COPY source {src_rel!r} is excluded by .dockerignore"
                    )
                target = (
                    dest_path / src_abs.name
                    if (dest_is_dir or len(instr.sources) > 1)
                    else dest_path
                )
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_abs, target)
            else:
                dest_path.mkdir(parents=True, exist_ok=True)
                for root_str, dirnames, filenames in os.walk(src_abs):
                    root = Path(root_str)
                    rel_dir = root.relative_to(REPO_ROOT).as_posix()
                    # Only prune ignored subtrees when no negation rule can re-include descendants.
                    if not has_negation_rules:
                        dirnames[:] = [
                            d
                            for d in dirnames
                            if not is_ignored_by_dockerignore(
                                f"{rel_dir}/{d}" if rel_dir != "." else d,
                                rules,
                            )
                        ]
                    for fname in filenames:
                        file_abs = root / fname
                        file_rel = file_abs.relative_to(REPO_ROOT).as_posix()
                        if is_ignored_by_dockerignore(file_rel, rules):
                            continue
                        rel_inside_src = file_abs.relative_to(src_abs)
                        target = dest_path / rel_inside_src
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(file_abs, target)

    return staging_root / install_workdir.lstrip("/")


def _build_wheel(source_dir: Path, dist_dir: Path) -> subprocess.CompletedProcess[str]:
    uv_bin = shutil.which("uv")
    assert uv_bin is not None, (
        "uv must be on PATH to build the wheel from the staged image context"
    )
    return subprocess.run(
        [uv_bin, "build", "--wheel", "--out-dir", str(dist_dir), str(source_dir)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_dockerignore_matcher_follows_docker_semantics() -> None:
    rules_dir = _parse_dockerignore("python\nexamples\n!examples/eval_suite.json\n")
    assert not is_ignored_by_dockerignore("examples/eval_suite.json", rules_dir)
    assert is_ignored_by_dockerignore("examples/harness/a/b.py", rules_dir)
    assert is_ignored_by_dockerignore("python/sdk/foo.py", rules_dir)

    rules_glob = _parse_dockerignore(
        "python\nartifacts\nexamples/*\n!examples/eval_suite.json\n"
    )
    assert not is_ignored_by_dockerignore("examples/eval_suite.json", rules_glob)
    assert is_ignored_by_dockerignore("examples/other.json", rules_glob)
    assert is_ignored_by_dockerignore("examples/harness/a/b.py", rules_glob)
    assert is_ignored_by_dockerignore("python/sdk/foo.py", rules_glob)
    # Anchored at context root: `artifacts` excludes top-level `artifacts/...`,
    # NOT `src/fi/simulate/artifacts/...`.
    assert is_ignored_by_dockerignore("artifacts/run.json", rules_glob)
    assert not is_ignored_by_dockerignore(
        "src/fi/simulate/artifacts/manifest.py", rules_glob
    )


def test_package_install_regex_does_not_cross_shell_separators() -> None:
    assert _PACKAGE_INSTALL_RE.search("RUN uv pip install --no-deps .")
    assert _PACKAGE_INSTALL_RE.search("RUN python3 -m pip install '.[livekit]'")
    assert not _PACKAGE_INSTALL_RE.search("RUN pip install requests && ls .")
    assert not _PACKAGE_INSTALL_RE.search("RUN pip install requests; echo .")


_PACKAGE_DOCKERFILES = _find_package_installing_dockerfiles()


def test_package_installing_dockerfile_discovery_is_complete() -> None:
    names = {p.name for p in _PACKAGE_DOCKERFILES}
    assert {"Dockerfile.hosted", "Dockerfile.sandbox"}.issubset(names), (
        f"Expected Dockerfile.hosted and Dockerfile.sandbox in discovered set, got {sorted(names)}"
    )
    assert "Dockerfile.hosted.desktop" not in names


@pytest.mark.parametrize(
    "dockerfile",
    _PACKAGE_DOCKERFILES,
    ids=[p.name for p in _PACKAGE_DOCKERFILES],
)
def test_every_wheel_build_input_survives_each_image_context(dockerfile: Path) -> None:
    rules = _parse_dockerignore(
        (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
    )
    _, copies = _copies_before_package_install(dockerfile)
    force_include = _wheel_force_include()
    assert force_include, (
        "expected [tool.hatch.build.targets.wheel.force-include] entries"
    )

    for rel_source in force_include:
        assert not is_ignored_by_dockerignore(rel_source, rules), (
            f"Wheel force-include input {rel_source!r} is excluded by .dockerignore "
            f"(breaks {dockerfile.name}); add a `!{rel_source}` exception."
        )
        assert any(_copy_covers_source(c, rel_source) for c in copies), (
            f"Wheel force-include input {rel_source!r} is not copied into {dockerfile.name} "
            f"before its package install RUN; add a COPY instruction for {rel_source!r}."
        )


@pytest.mark.parametrize(
    "dockerfile",
    _PACKAGE_DOCKERFILES,
    ids=[p.name for p in _PACKAGE_DOCKERFILES],
)
def test_wheel_builds_from_each_image_context(dockerfile: Path, tmp_path: Path) -> None:
    rules = _parse_dockerignore(
        (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
    )
    staged_workdir = _stage_image_context(dockerfile, rules, tmp_path / "rootfs")
    dist_dir = tmp_path / "dist"
    proc = _build_wheel(staged_workdir, dist_dir)
    assert proc.returncode == 0, (
        f"Wheel build failed from {dockerfile.name}'s pre-install COPY context:\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )

    wheels = list(dist_dir.glob("agent_learning_kit-*.whl"))
    assert len(wheels) == 1, f"Expected 1 built wheel, found {wheels}"
    force_include = _wheel_force_include()
    with zipfile.ZipFile(wheels[0]) as zf:
        names = set(zf.namelist())
        assert "fi/__init__.py" not in names, (
            "wheel must keep pure PEP 420 fi/ namespace"
        )
        for src, target in force_include.items():
            assert target in names, (
                f"{dockerfile.name} wheel is missing force-include target {target!r} (from {src!r})"
            )
