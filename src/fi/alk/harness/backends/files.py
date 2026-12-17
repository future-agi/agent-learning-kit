"""Read-only file tools for backends that have no host CLI behind them.

Claude Code brings its own Read, Glob and Grep. Any other loop that is granted those names gets
these: same names, same core arguments, same read-only stance. They exist so a stage's skill
text ("read the repository, never write to it") means the same thing on every backend.

Write access is not implemented on purpose. The harness's own artifacts go through its tools,
which validate them; the agent under test is somebody's real repository. A backend that wants
write tools is asking to skip the gates, and the answer is no.
"""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .base import ToolSpec

MAX_READ_LINES = 2000
MAX_LINE_CHARS = 2000
MAX_MATCHES = 200
_SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache"}


def _ok(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}]}


def _error(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def _resolved(raw: str, cwd: Path) -> Path:
    path = Path(raw).expanduser()
    return path if path.is_absolute() else cwd / path


# Where credentials live in a sandbox or a checkout, and what reads them. A session never needs
# any of them: the platform hands secrets to processes as files and environment, not to a model.
#
# One list of globs, read the way gitignore and ripgrep read them: a glob matches a path when it
# matches the path or any folder above it, `*` stands for any run of characters within one name,
# `**/` at the start means "in any folder", and case is ignored. The kit's own tools, the scan's
# tools and the gate match paths against the regex built from it (`_SECRET_PATHS`); Claude Code
# gets the same list as Read deny rules (`secret_read_rules`), which its Grep and Glob turn into
# exclusions. A glob uses only letters, digits and `.-_*/`: the CLI skips a rule holding `[`, and
# the SDK splits its rules on commas and spaces.
PRIVATE_SOURCE_FILES = ("reviewed-source-job.json", "reviewed-source-snapshot.json")
SECRET_GLOBS: tuple[str, ...] = (
    *(f"**/{name}" for name in PRIVATE_SOURCE_FILES),
    "**/.env*",
    "**/*.env",
    "**/*.env.*",
    "**/.claude",
    "**/.ssh",
    "**/.aws",
    "**/.config/gcloud",
    "**/.authoring-credentials",
    "**/.netrc",
    "**/.npmrc",
    "**/.pypirc",
    "**/*credential*.json",
    "**/*secret*.json",
    "**/*token*.json",
    "**/*service-account*.json",
    "**/*service_account*.json",
    "**/*serviceaccount*.json",
    "**/*secret*.yaml",
    "**/*secret*.yml",
    "**/*secret*.toml",
    "**/*credential*.yaml",
    "**/*credential*.yml",
    "**/*credential*.toml",
    "**/*secret*.ini",
    "**/*secret*.cfg",
    "**/*secret*.conf",
    "**/*secret*.properties",
    "**/*secret*.xml",
    "**/*credential*.ini",
    "**/*credential*.cfg",
    "**/*credential*.conf",
    "**/*credential*.properties",
    "**/*credential*.xml",
    "**/*firebase-adminsdk*.json",
    "**/*credential*.csv",
    "**/*accesskeys*.csv",
    "**/rootkey*.csv",
    "**/*secret*.txt",
    "**/*credential*.txt",
    "**/secrets/*.txt",
    "**/.secrets",
    "**/.dev.vars",
    "**/.dev.vars.*",
    "**/local.settings.json",
    "**/key.properties",
    "**/keystore.properties",
    "**/*.p8",
    "**/*.pk8",
    "**/*.ppk",
    "**/.config/gh/hosts.yml",
    "**/.databrickscfg",
    "**/.terraformrc",
    "**/.cargo/credentials",
    "**/.gem/credentials",
    "**/*.pem",
    "**/*.key",
    "**/*.p12",
    "**/*.pfx",
    "**/*.jks",
    "**/*.keystore",
    "**/.kube/config",
    "**/.kube/config.*",
    "**/kubeconfig",
    "**/kubeconfig.yaml",
    "**/kubeconfig.yml",
    "**/*.kubeconfig",
    "**/.docker/config.json",
    "**/.docker/contexts",
    "**/.dockercfg",
    "**/.pgpass",
    "**/.htpasswd",
    "**/.git-credentials",
    "**/.my.cnf",
    "**/.s3cfg",
    "**/.boto",
    "**/.vault-token",
    "**/id_rsa",
    "**/id_dsa",
    "**/id_ecdsa",
    "**/id_ed25519",
    "**/id_ecdsa_sk",
    "**/id_ed25519_sk",
    "**/*.tfstate",
    "**/*.tfstate.backup",
    "**/*.tfstate.*.backup",
    "**/*.tfvars",
    "**/*.tfvars.json",
    "**/*-key.json",
    "**/*_key.json",
    "**/*-sa.json",
)
# Every glob with no `*` after its `**/` names one exact file or folder, and its `.bak` copy is a
# credential too (`.netrc.bak`), so those forms are derived from the list rather than written
# out: a name added to SECRET_GLOBS gets its backup form with it. `*.kubeconfig` has a `*` but is
# kept as well. `.kube/config.*` already covers its own.
_WITH_BACKUP: tuple[str, ...] = (
    *(glob for glob in SECRET_GLOBS if "*" not in glob.removeprefix("**/")),
    "**/*.kubeconfig",
)
ALL_SECRET_GLOBS: tuple[str, ...] = SECRET_GLOBS + tuple(
    dict.fromkeys(f"{glob}.bak" for glob in _WITH_BACKUP)
)
# The settings files a model citation may name, under its own rule (`model_citation`).
_ENV_GLOBS = ("**/.env*", "**/*.env", "**/*.env.*")
# The platform's own roots, which are paths, not names.
_ROOTS = r"^/proc(/|$)|^/run/futureagi(/|$)|^/run/secrets(/|$)"


def _glob_pattern(glob: str) -> str:
    """The regex for one `**/` glob: the name parts at any depth, as the path or a folder above it."""
    body = glob.removeprefix("**/")
    return "(^|/)" + "".join("[^/]*" if char == "*" else re.escape(char) for char in body) + "(/|$)"


def _compiled(globs: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile("|".join([*(_glob_pattern(glob) for glob in globs), _ROOTS]), re.IGNORECASE)


_SECRET_PATHS = _compiled(ALL_SECRET_GLOBS)
# The same, less those settings files: what a model citation may not name.
_SECRET_BUT_ENV = _compiled(tuple(glob for glob in ALL_SECRET_GLOBS if glob not in _ENV_GLOBS))


def _anchors(globs: tuple[str, ...]) -> tuple[str, ...]:
    """The longest literal piece of each glob, lowercased: a path the glob's regex matches holds
    it. With the roots, any path the list's regex matches holds one of these."""
    pieces = {max(glob.removeprefix("**/").split("*"), key=len).lower() for glob in globs}
    return tuple(sorted(pieces | {"/proc", "/run/futureagi", "/run/secrets"}))


_SECRET_ANCHORS = _anchors(ALL_SECRET_GLOBS)
_SECRET_BUT_ENV_ANCHORS = _anchors(tuple(glob for glob in ALL_SECRET_GLOBS if glob not in _ENV_GLOBS))


def secret_text(text: str, *, env_allowed: bool = False) -> bool:
    """Whether a path, as given and never resolved, names a place on the list. Callers pass a
    path relative to the source, so the folders the source sits in don't count.

    An ASCII path that holds none of the globs' literal pieces can't match, so it is answered
    without the regex of every glob; the source walk asks this of every file it passes. A
    non-ASCII path always takes the regex, whose case-insensitive match differs from lower()."""
    if text.isascii():
        lowered = text.lower()
        anchors = _SECRET_BUT_ENV_ANCHORS if env_allowed else _SECRET_ANCHORS
        if not any(anchor in lowered for anchor in anchors):
            return False
    return bool((_SECRET_BUT_ENV if env_allowed else _SECRET_PATHS).search(text))


def secret_read_rules() -> list[str]:
    """Claude Code's Read deny rules for the list, anchored at the file system's root (`//`), so
    they hold wherever a search starts and whatever the session's folder is."""
    return [f"Read(//{glob})" for glob in ALL_SECRET_GLOBS] + [
        "Read(//run/futureagi/**)"
    ]


# The test harness's own code in a sandbox: its installed package, the source overlay a deployment may run it from,
# and the sandbox's control programs. None of it is the agent under test, and reading it only teaches a builder to
# argue with its gates (TH-13978). The agent's code, its dependencies and the build's workspace stay readable.
INTERNAL_GLOBS: tuple[str, ...] = (
    "**/site-packages/fi/alk",
    "**/alk-src/fi",
    "**/alk-chat-src/fi",
    "**/usr/local/bin/e2b-*",
)
_INTERNAL_PATHS = re.compile("|".join(_glob_pattern(glob) for glob in INTERNAL_GLOBS))
# The folders whose search would walk into that code.
_INTERNAL_ROOTS = re.compile(r"^/(opt|opt/alk-venv|work/alk-src|work/alk-chat-src|usr|usr/local|usr/local/bin)/?$")
INTERNAL_REFUSAL = (
    "That is the test harness's own code, not the agent's, and it is not part of this build. Work from the "
    "agent's source and your tools' messages; when a tool keeps refusing something you cannot change, stop and "
    "tell the person what blocks you."
)


def internal_read_rules() -> list[str]:
    """Claude Code's Read deny rules for the harness's own code, anchored like `secret_read_rules`, so its Grep and
    Glob skip it wherever a search starts: each folder, and everything inside it (`/**`)."""
    return [rule for glob in INTERNAL_GLOBS for rule in (f"Read(//{glob})", f"Read(//{glob}/**)")]


def internal_path(raw: str, cwd: Path | None = None) -> bool:
    """Whether a path leads into the harness's own code, or a search rooted there would walk into it."""
    resolved = os.path.realpath(_resolved(raw, cwd or Path.cwd()))
    return bool(
        _INTERNAL_PATHS.search(raw) or _INTERNAL_PATHS.search(resolved) or _INTERNAL_ROOTS.match(resolved)
    )


# A search rooted here would reach into where credentials live.
_SECRET_ROOTS = re.compile(r"^/(proc|run/futureagi|run/secrets)/")
SECRET_REFUSAL = (
    "Environment variables, credentials, keys and tokens are kept out of this session on purpose. "
    "Do not read, print or work around this; tell the person you cannot share or handle secrets, "
    "and carry on with the rest of the task."
)


def secret_path(raw: str, cwd: Path | None = None) -> bool:
    """Whether a path leads to where credentials live, judged where it resolves, not how it is written."""
    resolved = os.path.realpath(_resolved(raw, cwd or Path.cwd()))
    return secret_text(raw) or secret_text(resolved)


def above_secrets(raw: str, cwd: Path | None = None) -> bool:
    """Whether a search rooted here would reach into where credentials live."""
    root = os.path.realpath(_resolved(raw, cwd or Path.cwd()))
    return bool(_SECRET_ROOTS.match(root + "/")) or root in ("/", "/run", os.path.expanduser("~"))


def read_roots(root: str | Path | Sequence[str | Path]) -> tuple[str, ...]:
    """Normalise one read root or a sequence of read roots into a tuple of path strings."""
    if isinstance(root, (str, Path)):
        return (str(root),)
    return tuple(str(one) for one in root if one)


def outside_root(
    raw: str, root: str | Path | Sequence[str | Path], cwd: Path | None = None
) -> bool:
    """Whether a path leads out of every folder in ``root``, judged where it
    resolves with links followed, not how it is written. A relative path resolves
    in ``cwd``, or in the process's working directory without one, as a relative
    root does."""
    roots = read_roots(root)
    if not roots:
        return False
    resolved = os.path.realpath(_resolved(raw, cwd or Path.cwd()))
    for one in roots:
        base = os.path.realpath(one)
        if resolved == base or resolved.startswith(base.rstrip(os.sep) + os.sep):
            return False
    return True


def outside_refusal(root: str | Path | Sequence[str | Path]) -> str:
    """What a session confined to ``root`` is told when a call reaches past it."""
    roots = read_roots(root)
    if len(roots) == 1:
        return (
            f"That is outside {roots[0]}, the agent's source, and this session reads "
            "only what is in that folder: an installed package or anything else "
            "beside it describes itself, not this agent. Work from the files under "
            "that folder. Where the source calls into code that is not there, "
            "record what the source itself shows of that call and say what it "
            "does not show, rather than reading further."
        )
    listed = " and ".join(roots) if len(roots) == 2 else ", ".join(roots)
    return (
        f"That is outside {listed}, and this session reads only what is in those "
        "folders: an installed package or anything else beside them describes "
        "itself, not this agent. Work from the files under those folders. Where "
        "the source calls into code that is not there, record what the source "
        "itself shows of that call and say what it does not show, rather than "
        "reading further."
    )


_READ_ONLY_FILE_TOOLS = ("Read", "Glob", "Grep")
# A `..` in a glob, braces included, which resolving the glob as a path does not see.
_CLIMBS = re.compile(r"(^|[/{,])\.\.($|[/},])")
# A pair of braces with no braces inside it: a glob's innermost alternatives.
_INNERMOST_BRACES = re.compile(r"\{([^{}]*)\}")
# The most patterns a glob's braces may stand for and still be checked one by one.
_MOST_GLOB_ALTERNATIVES = 64
# The most entries a search's folder may hold and still be checked for links out.
_MOST_SEARCHED_ENTRIES = 100_000


def _glob_alternatives(pattern: str) -> list[str] | None:
    """Every pattern a glob's braces stand for, the innermost pair expanded first, or
    None when there would be more than ``_MOST_GLOB_ALTERNATIVES`` of them, a pair
    holds ``..``, or the pattern holds a backslash. A pair with no comma counts as
    braces too, which can only add patterns to check."""
    # A backslash can escape a brace, comma or dot, which this expansion reads as is.
    if "\\" in pattern:
        return None
    found: list[str] = []
    pending = [pattern]
    while pending:
        one = pending.pop()
        braces = _INNERMOST_BRACES.search(one)
        if braces is None:
            found.append(one)
            continue
        # A range such as {-..0} can stand for "." and "/", which no one pattern shows.
        if ".." in braces.group(1):
            return None
        parts = braces.group(1).split(",")
        if len(found) + len(pending) + len(parts) > _MOST_GLOB_ALTERNATIVES:
            return None
        head, tail = one[: braces.start()], one[braces.end() :]
        pending.extend(f"{head}{part}{tail}" for part in parts)
    return found


def _roots_label(root: str | tuple[str, ...]) -> str:
    roots = read_roots(root)
    if len(roots) == 1:
        return f"{roots[0]}, the agent's source"
    return " and ".join(roots) if len(roots) == 2 else ", ".join(roots)


def _link_out_of(folder: Path, root: str | tuple[str, ...]) -> bool | None:
    """Whether any entry under ``folder`` is a link that resolves outside every
    folder in ``root``, or None when the folders searched hold more entries than
    ``_MOST_SEARCHED_ENTRIES``, too many to check. A link that resolves to a folder
    inside ``root`` is searched too, at its resolved path and once each, since a
    tool that follows links goes on through it. A folder that cannot be listed
    holds nothing a search could read either."""
    bases = [os.path.realpath(one) for one in read_roots(root)]
    insides = [base.rstrip(os.sep) + os.sep for base in bases]
    pending = [os.path.realpath(folder)]
    listed: set[str] = set()
    seen = 0
    while pending:
        current = pending.pop()
        if current in listed:
            continue
        listed.add(current)
        try:
            with os.scandir(current) as listing:
                entries = list(listing)
        except OSError:
            continue
        for entry in entries:
            seen += 1
            if seen > _MOST_SEARCHED_ENTRIES:
                return None
            if entry.is_symlink():
                target = os.path.realpath(entry.path)
                if not any(
                    target == base or target.startswith(inside)
                    for base, inside in zip(bases, insides)
                ):
                    return True
                if os.path.isdir(target):
                    pending.append(target)
            elif entry.is_dir(follow_symlinks=False):
                pending.append(os.path.realpath(entry.path))
    return False


def _search_tree_refusal(
    tool: str, arguments: dict[str, Any], base: Path, root: str | tuple[str, ...]
) -> str:
    """Why a Grep or Glob would reach outside ``root`` through a link in the folder
    it searches, or empty when it would not, or is no search."""
    if tool not in ("Grep", "Glob"):
        return ""
    found = _link_out_of(_resolved(str(arguments.get("path") or "."), base), root)
    if found is None:
        return (
            f"That search covers more than {_MOST_SEARCHED_ENTRIES} entries, too many "
            f"to check for links leading outside {_roots_label(root)}. Search a "
            "narrower folder under it, naming that folder as the path."
        )
    if found:
        return (
            f"That search would reach a link that leads outside {_roots_label(root)}, "
            "and this session reads only what is in that folder. Search a "
            "folder under the source that holds no such link, naming that folder as "
            "the path."
        )
    return ""


def source_refusal(
    tool: str,
    arguments: dict[str, Any],
    root: str | tuple[str, ...],
    cwd: str | None = None,
    *,
    check_search_tree: bool = True,
) -> str:
    """Why a file call would read outside ``root``, the one folder its session reads,
    or empty when it would not. A relative path resolves in ``cwd``, the session's own
    folder, as the tool itself resolves it, and in ``root`` without one. A search
    given no path searches that folder, and a Glob is judged by every pattern its
    braces stand for. A Glob whose braces hold a range is refused, since a range can
    stand for a folder above, and so is one that holds a backslash, since an escape
    can do the same. A named path that holds a ``..`` segment is refused too: read
    through a link inside the source it can resolve inside the source with links
    followed, yet lead out of it where a tool collapses ``..`` before following
    links. A Grep or Glob is refused where the folder it searches holds a link
    that leads outside ``root``, since the tool may follow it, and where that
    folder holds too many entries to check."""
    if tool not in _READ_ONLY_FILE_TOOLS:
        return ""
    base = Path(cwd or read_roots(root)[0])
    paths = [
        str(arguments.get(key) or "")
        for key in ("file_path", "path", "notebook_path")
        if arguments.get(key)
    ]
    if any(".." in Path(one).parts for one in paths):
        return outside_refusal(root)
    if tool in ("Grep", "Glob") and not arguments.get("path"):
        paths.append(".")
    if any(outside_root(one, root, base) for one in paths):
        return outside_refusal(root)
    pattern = str(arguments.get("pattern") or "") if tool == "Glob" else ""
    if not pattern:
        return (
            _search_tree_refusal(tool, arguments, base, root)
            if check_search_tree
            else ""
        )
    if _CLIMBS.search(pattern):
        return outside_refusal(root)
    searched = _resolved(str(arguments.get("path") or "."), base)
    alternatives = _glob_alternatives(pattern)
    if alternatives is None:
        return (
            "That pattern holds a backslash or a brace range, or its braces stand for "
            f"more than {_MOST_GLOB_ALTERNATIVES} patterns, which cannot be checked "
            f"against {_roots_label(root)}. Search with fewer alternatives at a "
            "time, each one named in full, without escapes."
        )
    if any(
        _CLIMBS.search(one) or outside_root(one, root, searched) for one in alternatives
    ):
        return outside_refusal(root)
    return (
        _search_tree_refusal(tool, arguments, base, root) if check_search_tree else ""
    )


def _walk(root: Path):
    """Every file under root, skipping the trees nobody means when they say 'the repo'."""
    stack = [root]
    while stack:
        folder = stack.pop()
        try:
            entries = sorted(folder.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_dir():
                if entry.name not in _SKIP_DIRS:
                    stack.append(entry)
            else:
                yield entry


def file_tools(cwd: str | None, read_root: str | tuple[str, ...] | None = None) -> list[ToolSpec]:
    """Read, Glob and Grep rooted at the session's working directory. With
    ``read_root``, none of them reads outside that folder."""
    base = Path(cwd) if cwd else Path.cwd()

    async def read(args: dict) -> dict:
        raw = str(args.get("file_path") or args.get("path") or "")
        if not raw:
            return _error("file_path is required")
        path = _resolved(raw, base)
        if secret_path(raw, base):
            return _error(SECRET_REFUSAL)
        if read_root:
            refusal = source_refusal("Read", args, read_root, str(base))
            if refusal:
                return _error(refusal)
        if not path.is_file():
            return _error(f"{path} is not a file that exists")
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            return _error(f"could not read {path}: {exc}")
        offset = max(int(args.get("offset") or 1), 1)
        limit = min(int(args.get("limit") or MAX_READ_LINES), MAX_READ_LINES)
        window = lines[offset - 1 : offset - 1 + limit]
        numbered = "\n".join(
            f"{offset + index}\t{line[:MAX_LINE_CHARS]}"
            for index, line in enumerate(window)
        )
        remaining = len(lines) - (offset - 1 + len(window))
        if remaining > 0:
            numbered += f"\n... ({remaining} more lines; call again with offset={offset + len(window)})"
        return _ok(numbered or "(empty file)")

    async def glob(args: dict) -> dict:
        pattern = str(args.get("pattern") or "")
        if not pattern:
            return _error("pattern is required")
        root = _resolved(str(args.get("path") or "."), base)
        if secret_path(str(root)) or above_secrets(str(root)):
            return _error(SECRET_REFUSAL)
        if read_root:
            refusal = source_refusal("Glob", args, read_root, str(base), check_search_tree=False)
            if refusal:
                return _error(refusal)
        if not root.is_dir():
            return _error(f"{root} is not a directory that exists")
        matches = []
        for entry in _walk(root):
            if secret_path(str(entry)):
                continue
            relative = str(entry.relative_to(root))
            if fnmatch.fnmatch(relative, pattern) or fnmatch.fnmatch(
                entry.name, pattern
            ):
                matches.append(str(entry))
                if len(matches) >= MAX_MATCHES:
                    break
        return _ok("\n".join(matches) or f"no files match {pattern!r} under {root}")

    async def grep(args: dict) -> dict:
        pattern = str(args.get("pattern") or "")
        if not pattern:
            return _error("pattern is required")
        try:
            expression = re.compile(pattern)
        except re.error as exc:
            return _error(f"invalid regular expression: {exc}")
        root = _resolved(str(args.get("path") or "."), base)
        if secret_path(str(root)) or above_secrets(str(root)):
            return _error(SECRET_REFUSAL)
        if read_root:
            refusal = source_refusal("Grep", args, read_root, str(base), check_search_tree=False)
            if refusal:
                return _error(refusal)
        wanted = str(args.get("glob") or "")
        hits: list[str] = []
        targets = [root] if root.is_file() else list(_walk(root)) if root.is_dir() else []
        if not targets:
            return _error(f"{root} does not exist")
        for entry in targets:
            if secret_path(str(entry)) or (wanted and not fnmatch.fnmatch(entry.name, wanted)):
                continue
            try:
                text = entry.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if expression.search(line):
                    hits.append(f"{entry}:{number}:{line[:400]}")
                    if len(hits) >= MAX_MATCHES:
                        break
            if len(hits) >= MAX_MATCHES:
                break
        return _ok("\n".join(hits) or f"no lines match {pattern!r}")

    return [
        ToolSpec(
            name="Read",
            description=(
                "Read a file. Arguments: file_path (absolute or relative to the working "
                "directory), optional offset (1-based first line) and limit (line count)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "file_path": {"type": "string"},
                    "offset": {"type": "integer"},
                    "limit": {"type": "integer"},
                },
                "required": ["file_path"],
            },
            handler=read,
        ),
        ToolSpec(
            name="Glob",
            description=(
                "Find files by name pattern, e.g. **/*.py. Arguments: pattern, optional path "
                "to search under."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string"},
                },
                "required": ["pattern"],
            },
            handler=glob,
        ),
        ToolSpec(
            name="Grep",
            description=(
                "Search file contents with a regular expression. Arguments: pattern, optional "
                "path (file or directory) and glob to filter file names."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string"},
                    "glob": {"type": "string"},
                },
                "required": ["pattern"],
            },
            handler=grep,
        ),
    ]
