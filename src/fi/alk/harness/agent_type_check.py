"""Does an agent use a browser, crawling or computer-use tool, and what follows from that.

No code can say for certain what an agent's main job is, so this is one of two opinions: what the
source uses, set against what the model read. It calls no model and runs none of the agent's code,
and it needs no job or session, so a reading can be checked without a build.
"""

from __future__ import annotations

import csv
import fnmatch
import io
import json
import logging
import os
import re
import tokenize

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # Python 3.10 fallback
    try:
        import tomli as tomllib  # type: ignore[import-not-found,no-redef]
    except ModuleNotFoundError:
        tomllib = None  # type: ignore[assignment]
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from .credentials import imported_by_agent
from .failure_file import FAILURE_FILE
from .import_lines import (
    LARGEST_SEARCHED,
    SCRIPT_COMMENT_OR_STRING as _SCRIPT_COMMENT_OR_STRING,
    SEARCH_TOTAL,
    script_kept as _script_kept,
)
from .instrumentation_evidence import _SKIPPED_DIRECTORIES, _imports
from .job import FailureDomain, HarnessFailure, HarnessStage
from .python_source import (
    _RAW_SAFE_CODECS,
    LARGEST_PARSED_MODULE,
    EscapeBudget,
    ParseBudget,
    TokenBudget,
    _coding,
    parsed,
    read_module,
)
from .source_folder import agent_folder, is_within

logger = logging.getLogger(__name__)

AGENT_TYPE_UNSUPPORTED = "agent_type_unsupported"
# EX_CONFIG, which the platform doesn't retry even if it can't read the file.
EXIT_REFUSED = 78
BROWSER_IMPORTS = frozenset(
    {
        "playwright",
        "patchright",
        "camoufox",
        "playwright_stealth",
        "selenium",
        "seleniumbase",
        "seleniumwire",
        "undetected_chromedriver",
        "splinter",
        "pyppeteer",
        "pydoll",
        "DrissionPage",
        "zendriver",
        "nodriver",
        "botasaurus",
        "browser_use",
        "browser_use_sdk",
        "playwright_mcp",
        "stagehand",
        "browserbase",
        "steel",
        "hyperbrowser",
        "skyvern",
        "anchorbrowser",
        "agentql",
        "scrapy",
        "crawl4ai",
        "firecrawl",
        "crawlee",
        "scrapegraphai",
        "apify_client",
        "pyautogui",
        "pywinauto",
        "e2b_desktop",
        "nova_act",
        "cua_agent",
        "computer_agent",
        "gui_agents",
    }
)
BROWSER_PACKAGES = frozenset(
    {
        "playwright",
        "playwright-core",
        "@playwright/mcp",
        "playwright-mcp",
        "patchright",
        "puppeteer",
        "puppeteer-core",
        "selenium",
        "selenium-webdriver",
        "seleniumbase",
        "browser-use",
        "browser-use-sdk",
        "stagehand",
        "@browserbasehq/stagehand",
        "@browserbasehq/sdk",
        "crawlee",
        "firecrawl",
        "@mendable/firecrawl-js",
        "apify-client",
        "puppeteer-extra",
        "playwright-extra",
        "webdriverio",
        "cua-agent",
        "computer-agent",
        "gui-agents",
        "pyautogui",
        "pywinauto",
        "e2b-desktop",
        "nova-act",
    }
)
# Every package in these scopes drives a browser.
BROWSER_SCOPES = ("@crawlee/",)
# The tools' own API names only: the bare words turn up in prompts and tracing attributes.
TOOL_MARKER = re.compile(
    r"\bcomputer[_-]use[_-]preview\b|\bcomputer-use-20\d\d-\d\d-\d\d\b|\bComputerUse\b"
    r"""|\bcomputer_?[uU]se\b["']?\s*[:=]\s*\{\s*["']?environment\b"""
    r"|\bcomputer_\d{8}\b|@playwright/mcp|mcp-server-playwright"
)
# Hidden folders and folders named for tests or e2e describe the developer's setup too.
NOT_THE_AGENT = frozenset(
    {"docs", "doc", "examples", "example", "samples", "vendor", "third_party", "evals"}
)
# The three kinds a reading tells apart. A browser agent drives a web browser with a browser
# library; a computer-use agent acts through a screen (pixels, mouse and keyboard) and runs in a
# desktop environment; a crawler fetches pages by rule with no model choosing each step and is
# refused.
BROWSER = "browser"
COMPUTER_USE = "computer_use"
DESKTOP = "desktop"
CRAWLER = "crawler"
REFUSED_KINDS = (CRAWLER,)
SUPPORTED_WORK_KINDS = (COMPUTER_USE, BROWSER)
ENVIRONMENT_NEED_FOR_KIND = {BROWSER: BROWSER, COMPUTER_USE: DESKTOP}
# The answers a reading may give for each kind, beside the conversation modalities.
_KIND_ANSWERS = {
    COMPUTER_USE: (COMPUTER_USE, "cua", DESKTOP),
    CRAWLER: (CRAWLER,),
    BROWSER: (BROWSER,),
}
# What the code check finds, by kind, as `browser_tools_found` names them. Every other name is a
# browser tool.
COMPUTER_USE_TOOLS = frozenset(
    {
        "computer-use tool",
        "pyautogui",
        "pywinauto",
        "e2b-desktop",
        "cua-agent",
        "computer-agent",
        "gui-agents",
    }
)
_PEP503_NORMALIZE = re.compile(r"[-_.]+")
_PEP508_NAME = re.compile(r"^\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)")
_PYTHON_PACKAGE_CANONICAL: dict[str, str] = {
    **{
        _PEP503_NORMALIZE.sub("-", name).lower(): name.replace("_", "-")
        for name in BROWSER_IMPORTS
    },
    **{
        _PEP503_NORMALIZE.sub("-", name).lower(): name
        for name in BROWSER_PACKAGES
        if not name.startswith("@")
    },
}
CRAWLER_TOOLS = frozenset(
    {
        "scrapy",
        "crawl4ai",
        "firecrawl",
        "crawlee",
        "scrapegraphai",
        "apify-client",
        "@mendable/firecrawl-js",
        "@crawlee/*",
    }
)

# Every match of TOOL_MARKER starts with one of these, inside one name or string, so a file
# without one has no marker, and isn't tokenized to strip its comments.
_MARKER_START = re.compile(
    r"computer[_-]?[uU]se|ComputerUse|computer_\d{8}|@playwright/mcp|mcp-server-playwright"
)
_MARKER_START_BYTES = re.compile(_MARKER_START.pattern.encode())
_TOOLKIT = "PlayWrightBrowserToolkit"
# A whole name: no letter, digit or "_" before or after it. In a unicode-escape file read as bytes,
# an escape such as \t, \x20, \040 or \u0020 just before it counts as a boundary too.
_WHOLE_NAMES = {
    name: re.compile(
        # The name looked for first, so only the places it starts at are tried: eight lookbehinds
        # at every byte held the save 2.8 s.
        rf"(?={re.escape(name)})(?:(?<!\w)|(?<=\\[abfnrtv])|(?<=\\x[0-9A-Fa-f]{{2}})|(?<=\\[0-7])|(?<=\\[0-7]{{2}})"
        rf"|(?<=\\[0-7]{{3}})|(?<=\\u[0-9A-Fa-f]{{4}})|(?<=\\U[0-9A-Fa-f]{{8}})){re.escape(name)}(?!\w)",
        re.ASCII,
    )
    for name in BROWSER_IMPORTS
}
# The same, as bytes, for the unread files whose bytes are searched (see _may_name_a_tool).
_WHOLE_NAMES_BYTES = [
    (name.encode(), re.compile(pattern.pattern.encode(), re.ASCII))
    for name, pattern in _WHOLE_NAMES.items()
]
# A Python file that names none of these holds no browser import or tool marker, so it isn't parsed.
_PYTHON_NAMES = (
    *(name.encode() for name in sorted(BROWSER_IMPORTS)),
    _TOOLKIT.encode(),
    b"omputer",
)
_TEST_FILES = ("test_*.py", "*_test.py", "conftest.py", "*.test.*", "*.spec.*")
_SCRIPT_SUFFIXES = frozenset({".js", ".ts", ".mjs", ".cjs", ".tsx", ".jsx"})
_CODE_SUFFIXES = _SCRIPT_SUFFIXES | {".py"}
_LARGEST_CODE_FILE = 1024 * 1024
# What one scan searches with regular expressions in files it can't decode (see _tools_in).
_LARGEST_RAW_SEARCH = 1024 * 1024
# A file too big to read is searched as bytes for the names that would make it matter (see
# _may_name_a_tool), up to this size: a generated or data module of a few MB is cleared. Larger
# ones aren't read at all.
_LARGEST_UNREAD_SEARCHED = LARGEST_SEARCHED
# And what one scan searches of them in all. Every name is looked for in each file: about 18 ms a
# MiB on 3.12.3, crafted near misses included, so this much is about 0.15 s. A coding line naming a
# codec costs more: the lookup normalises the name in Python, so two crafted 4 MiB names took
# 0.31 s, and encodings._cache keeps each name it misses, 8 M characters for those two, for as long
# as the process runs. read_module looks up the names of files it reads the same way.
_UNREAD_SEARCH_TOTAL = SEARCH_TOTAL
# Past this a repository holds the conversation up for longer than the rest of the scan is worth.
_LARGEST_SCAN = 128 * 1024 * 1024
# Scripts are read by regular expressions that call back for every string or comment: 128 MB of
# crafted ones held the save 13 s. An agent's own scripts are far smaller.
_LARGEST_SCRIPT_SCAN = 16 * 1024 * 1024
# And the Python searched for the names it may hold: each file is searched once for each of
# about 35 names, and 128 MB of crafted ones held the save 1.7 s. An agent's own Python is far
# smaller.
_LARGEST_PYTHON_SCAN = 32 * 1024 * 1024
_LARGEST_RECORD = 1024 * 1024
# The scripts the walk reads to follow imports, while the conversation waits; bundling reads 32 MB.
_WALKED_SCRIPTS = 2 * 1024 * 1024
# The import names it tries then.
_WALKED_IMPORTS = 5_000
# And the Python it parses then, each reading of a file charged: twice the other scans' total, so an
# agent's own code of a few hundred KB isn't cut, while crafted files that only this walk parses
# hold the save about 1.3 s on 3.12 and 3.1 s on 3.11.
_WALKED_PARSED = 512 * 1024
# And the lookups on disk it makes then, a file found costing one for each part of its path: a name
# can resolve a package for each of its parts, and 1,000 crafted names took the save 12 s.
_WALKED_LOOKUPS = 100_000
# And the import lines it searches then, in the files its parse total keeps from being parsed, in
# all: the size of the unread-file search (see _UNREAD_SEARCH_TOTAL). Past it, the code left
# unread is a cut.
_WALKED_SEARCHED = _UNREAD_SEARCH_TOTAL
# Per scan, each record read once; a reopen of unchanged files reads none. Each row is parsed and
# kept, so short rows cost the most: a scan through 16 MiB of 7-byte rows takes 0.9 s. A whole
# 411-package environment unpacked in one folder came to 6.4 MiB.
_LARGEST_RECORDS = 16 * 1024 * 1024
# What each record costs at least, a disk block: an empty one still costs its folder and its
# look-ups, so the budget bounds how many are opened too.
_SMALLEST_RECORD = 4 * 1024
_NEAREST_RECORD_FOLDERS = 4
# What the folders at and above an agent's folder may read of records in all, at the save. Each
# row is parsed and kept, so short rows cost the most: 64 MiB of 7-byte rows took 2.0 s on 3.12.3,
# and this is about 0.5 s of them. A whole 411-package environment unpacked in one folder came
# to 6.4 MiB.
_RECORDS_AT_AND_ABOVE = 16 * 1024 * 1024
# The whole name, test data, or a test word and a helper word: "integration_tests" and
# "test_utils" hold tests, while "e2e_agent" and "testing_agent" hold agents, and test automation
# is a main kind of browser agent.
_TEST_FOLDER = re.compile(
    r"_*(?:(?:unit|integration|e2e)[_-]?)?(?:tests?|testing|test[_-]?data)_*|e2e"
    r"|.*[_-]test[_-]?data_*"
    r"|(?:tests?|testing)[_.-]?(?:utils?|helpers?|integration|ui|unit|e2e|old|fixtures?|support"
    r"|common|lib|mocks?|selenium|browser|functional|acceptance|scripts?)_*"
)
# A test word as the last part names tests in "functional_tests" but an agent in "web_testing" or
# "qa_e2e", so such a folder is skipped only when its own code is all tests.
_TESTS_LAST = re.compile(r".*[_-](?:tests?|testing|e2e)_*")


def _not_the_agent_dir(name: str, parent: str | None = None) -> bool:
    lowered = name.lower()
    return (
        name in _SKIPPED_DIRECTORIES
        or lowered in NOT_THE_AGENT
        or name.startswith(".")
        or _TEST_FOLDER.fullmatch(lowered) is not None
        or (
            parent is not None
            and _TESTS_LAST.fullmatch(lowered) is not None
            # The walk doesn't enter a linked folder, so what one holds doesn't matter.
            and not os.path.islink(os.path.join(parent, name))
            and _only_tests(os.path.join(parent, name))
        )
    )


def _listed(folder: str) -> tuple[list[str], list[str]]:
    """The code files directly in ``folder``, and the folders in it the walk would enter.

    A ``package.json`` is code here: it lists what the folder's scripts run. A package's
    ``__init__.py`` says nothing either way.
    """
    code: list[str] = []
    folders: list[str] = []
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                if not _not_the_agent_dir(entry.name):
                    folders.append(entry.name)
            elif (
                entry.is_file()
                and entry.name != "__init__.py"
                and (
                    entry.name == "package.json"
                    or os.path.splitext(entry.name)[1] in _CODE_SUFFIXES
                )
            ):
                code.append(entry.name)
    return code, folders


def _only_tests(folder: str) -> bool:
    """Whether ``folder`` holds tests alone: its own code files are all tests, one of them more
    than a ``conftest.py``, and no folder in it that holds code is other than named for tests.

    A folder of only folders may be the agent's own package. A folder in it holds code if it has
    a code file or a folder of its own: one level is looked at, and deeper is taken as code.
    """
    try:
        code, folders = _listed(folder)
        for name in folders:
            path = os.path.join(folder, name)
            inner, below = _listed(path)
            if _TESTS_LAST.fullmatch(name.lower()) is not None:
                # Tests alone, as the walk would judge it at the top, and nothing deeper.
                if below or (inner and not _tests_alone(inner)):
                    return False
            elif inner or below or os.path.isfile(os.path.join(path, "__init__.py")):
                return False
    except OSError:
        return False
    return _tests_alone(code)


def _tests_alone(code: list[str]) -> bool:
    return any(name.lower() != "conftest.py" for name in code) and all(
        _not_the_agent_file(name) for name in code
    )


def _not_the_agent_file(name: str) -> bool:
    lowered = name.lower()
    return any(fnmatch.fnmatchcase(lowered, pattern) for pattern in _TEST_FILES)


def _unpacked_at_top(
    root: Path,
    left: list[int] | None = None,
    read: dict[tuple[tuple[str, int], ...], frozenset[str]] | None = None,
) -> set[str] | frozenset[str]:
    """The files ``pip install -t .`` put beside the agent's code, by each distribution's record.

    Exact paths: one distribution shipping ``tools/x.py`` says nothing about the customer's own
    ``tools/``. ``left`` is the record bytes still to read, shared across one walk's folders.
    ``read`` holds, for one walk, the rows of each folder read whole, keyed by its records' names
    and sizes: a folder holding exactly those records again, as in one Lambda folder after
    another, shares them, unread, for an eighth of each record's size, at least 4 KiB each.
    Shared, so never changed. Every ``_agent_files`` walk shares, the agent folder's own walk in
    ``browser_tools_in_agent`` too; only its ``rows_of``, the records at and above the agent,
    doesn't.
    """
    names: set[str] = set()
    try:
        records = sorted(
            entry for entry in root.iterdir() if entry.name.endswith(".dist-info")
        )
    except OSError:
        return names
    if left is None:
        left = [_LARGEST_RECORDS]
    sized: list[tuple[str, Path, int]] = []
    whole = True
    for entry in records:
        # Each record costs at least a block, read or shared, so a folder of more than are left
        # can't be read whole, and its key could never be stored or matched. A spent budget stops
        # here, before any record is looked at.
        if len(sized) * _SMALLEST_RECORD > left[0]:
            whole = False
            break
        try:
            record = entry / "RECORD"
            # pip writes neither as a link, and following them reads one record once per link.
            if entry.is_symlink() or record.is_symlink():
                continue
            # A link to a device or a named pipe reports no size, and reading it never ends.
            if not record.is_file() or record.stat().st_size > _LARGEST_RECORD:
                continue
            sized.append((entry.name, record, record.stat().st_size))
        except OSError:
            continue
    key = tuple((name, size) for name, _, size in sized)
    shared = read.get(key) if read is not None and whole and key else None
    if shared is not None:
        left[0] -= sum(max(size // 8, _SMALLEST_RECORD) for _, _, size in sized)
        return shared if left[0] >= 0 else names
    for _, record, size in sized:
        try:
            left[0] -= max(size, _SMALLEST_RECORD)
            if left[0] < 0:
                whole = False
                break
            names.update(
                row[0]
                for row in csv.reader(io.StringIO(record.read_text(encoding="utf-8")))
                if row
            )
        except (OSError, ValueError, csv.Error):
            # Rows left out: another folder with this key must read its own.
            whole = False
            continue
    if read is not None and whole and key:
        read[key] = frozenset(names)
        return read[key]
    return names


def _agent_files(
    root: Path, left: list[int] | None = None, at_top: set[str] | None = None
) -> Iterator[Path]:
    # Unpacked distributions hold other people's code, whose SDKs name these tools whether or not
    # this agent uses them. Their records name those files wherever they were unpacked, so the
    # agent's own code beside them, as in a Lambda folder, is still read. One budget for the whole
    # walk: a repository can hold any number of folders. Rows stay relative to the folder whose
    # records hold them, as pip wrote them, so what is kept is the rows the budget lets in and that
    # folder's path once: how deep the folder sits doesn't multiply what each row costs.
    # ``at_top`` gets the rows of the records at the top, for a caller that would read them again.
    unpacked: dict[str, set[str] | frozenset[str]] = {}
    # The folders above this one whose records gave rows, nearest last. The walk goes top down, so
    # leaving a folder is seeing a directory that isn't under it.
    holding: list[str] = []
    read: dict[tuple[tuple[str, int], ...], frozenset[str]] = {}
    if left is None:
        left = [_LARGEST_RECORDS]
    top = os.fspath(root)
    for directory, subdirectories, files in os.walk(root):
        while holding and not directory.startswith(holding[-1] + os.sep):
            del unpacked[holding.pop()]
        if any(name.endswith(".dist-info") for name in subdirectories):
            rows = _unpacked_at_top(Path(directory), left, read)
            if rows:
                unpacked[directory] = rows
                holding.append(directory)
            if at_top is not None and directory == top:
                at_top |= rows
        subdirectories[:] = [
            name for name in subdirectories if not _not_the_agent_dir(name, directory)
        ]
        # Once the budget is spent, which folders' packages count mustn't depend on the order the
        # disk lists folders in.
        subdirectories.sort()
        # Real layouts nest one or two, as a vendored package's own vendored ones. Checking every
        # file against a crafted chain of them would cost the chain's depth per file; a file the
        # nearest few don't name is read, which only means reading more.
        nearest = holding[-_NEAREST_RECORD_FOLDERS:]
        for name in files:
            path = os.path.join(directory, name)
            if not _not_the_agent_file(name) and not any(
                path[len(top) + 1 :] in unpacked[top] for top in nearest
            ):
                yield Path(path)


def _packages_used(path: Path) -> set[str] | None:
    """The browser packages ``path`` lists, or None when it can't be read: npm may still read it.

    Read as Node reads it, a byte that isn't UTF-8 becoming a replacement character. Text that
    isn't JSON lists nothing: npm refuses it too.
    """
    try:
        # A link to nothing or a pipe isn't a manifest npm reads either.
        if not path.is_file():
            return set()
        # Windows editors often save a BOM, which json refuses.
        text = path.read_text(encoding="utf-8", errors="replace").removeprefix("\ufeff")
        # JSON.parse reads an integer of any length, which json refuses past 4,300 digits; the
        # scan uses no numbers, so they're kept as text.
        manifest = json.loads(text, parse_int=str)
    except (OSError, RecursionError):
        return None
    except ValueError:
        return set()
    if not isinstance(manifest, dict):
        return set()
    names: set[str] = set()
    # A test-automation agent usually lists its browser library as a dev dependency.
    for field in ("dependencies", "devDependencies", "optionalDependencies"):
        listed = manifest.get(field)
        if isinstance(listed, dict):
            names.update(listed)
    found = names & BROWSER_PACKAGES
    # The scope, not the key: the rest of a scoped name is the customer's, of any length, and only
    # names from these lists reach the message, its details and the second look.
    found.update(
        f"{scope}*"
        for scope in BROWSER_SCOPES
        for name in names
        if name.startswith(scope)
    )
    return found


def _is_python_manifest(path: Path) -> bool:
    name = path.name.lower()
    return name == "pyproject.toml" or (
        name.startswith("requirements") and name.endswith(".txt")
    )


def _match_python_requirement(spec: str) -> str | None:
    match = _PEP508_NAME.match(spec)
    if not match:
        return None
    normalized = _PEP503_NORMALIZE.sub("-", match.group(1)).lower()
    return _PYTHON_PACKAGE_CANONICAL.get(normalized)


def _python_manifest_packages(path: Path) -> set[str] | None:
    """Browser/CUA packages declared in ``pyproject.toml`` or ``requirements*.txt``."""
    try:
        if not path.is_file():
            return set()
        text = path.read_text(encoding="utf-8", errors="replace").removeprefix("\ufeff")
    except (OSError, RecursionError):
        return None
    found: set[str] = set()
    if path.name.lower() == "pyproject.toml":
        if tomllib is None:
            return set()
        try:
            doc = tomllib.loads(text)
        except (ValueError, tomllib.TOMLDecodeError):
            return set()
        if not isinstance(doc, dict):
            return set()
        specs: list[str] = []
        project = doc.get("project")
        if isinstance(project, dict):
            deps = project.get("dependencies")
            if isinstance(deps, list):
                specs.extend(item for item in deps if isinstance(item, str))
            opt = project.get("optional-dependencies")
            if isinstance(opt, dict):
                for group in opt.values():
                    if isinstance(group, list):
                        specs.extend(item for item in group if isinstance(item, str))
        dep_groups = doc.get("dependency-groups")
        if isinstance(dep_groups, dict):
            for group in dep_groups.values():
                if isinstance(group, list):
                    specs.extend(item for item in group if isinstance(item, str))
        tool = doc.get("tool")
        if isinstance(tool, dict):
            poetry = tool.get("poetry")
            if isinstance(poetry, dict):
                pdeps = poetry.get("dependencies")
                if isinstance(pdeps, dict):
                    specs.extend(str(k) for k in pdeps if str(k).lower() != "python")
                pgroups = poetry.get("group")
                if isinstance(pgroups, dict):
                    for g in pgroups.values():
                        if isinstance(g, dict) and isinstance(
                            g.get("dependencies"), dict
                        ):
                            specs.extend(str(k) for k in g["dependencies"])
        for spec in specs:
            matched = _match_python_requirement(spec)
            if matched:
                found.add(matched)
        return found

    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        matched = _match_python_requirement(line)
        if matched:
            found.add(matched)
    return found


def _imports_in(text: str, path: Path) -> set[str] | None:
    """The modules ``text`` imports, or None when it won't parse: then they're unknown, not none."""
    # One file at a time: a customer's odd file can run the parser out of memory, and that mustn't
    # take the rest of the scan, or the reading it serves, down with it.
    tree = parsed(text)
    if tree is None:
        logger.debug("agent type scan read no imports from %s", path)
        return None
    return _imports(tree)


def _largest_read(path: Path) -> int:
    # Python is parsed, which costs a crafted file the square of its size.
    if path.suffix == ".py":
        return min(_LARGEST_CODE_FILE, LARGEST_PARSED_MODULE)
    return _LARGEST_CODE_FILE


def _modules_at_top(
    root: Path, unpacked: set[str] | frozenset[str] | None = None
) -> set[str]:
    """What sits ahead of an installed package on the import path, so isn't that package.

    ``unpacked`` is the folder's record rows, when the caller has read them already.
    """
    if unpacked is None:
        unpacked = _unpacked_at_top(root)
    try:
        return {
            entry.stem if entry.is_file() else entry.name
            for entry in root.iterdir()
            if entry.name not in unpacked
            and f"{entry.name}/__init__.py" not in unpacked
            and (entry.suffix == ".py" or (entry / "__init__.py").is_file())
        }
    except OSError:
        return set()


def _python_code(tokens: list[tokenize.TokenInfo]) -> str:
    return " ".join(token.string for token in tokens if token.type != tokenize.COMMENT)


def _python_markers(text: str, tokens: TokenBudget, path: Path) -> set[str] | None:
    """The tool markers in ``text``'s code, or None when the scan's tokenizing ran out first."""
    if not _MARKER_START.search(text):
        return set()
    if not tokens.spend(text):
        # Past the total, comments can't be told from code, and a marker in one would refuse a
        # browser reading without its second look; so the file's markers aren't read, and the
        # scan says it was cut.
        return None
    try:
        found = tokens.tokens(text)
    except (ValueError, SyntaxError, SystemError, tokenize.TokenError) as error:
        # The type only: the error can quote a line of the customer's file.
        logger.debug(
            "agent type scan read no markers from %s: %s", path, type(error).__name__
        )
        return set()
    # Past the work, too, the file's markers aren't read.
    return None if found is None else _markers(_python_code(found))


def _markers(code: str) -> set[str]:
    return {
        "Playwright MCP" if "playwright" in hit.group() else "computer-use tool"
        for hit in TOOL_MARKER.finditer(code)
    }


def _markers_in(path: Path) -> set[str]:
    """A script's markers; Python's are read by ``_python_markers``."""
    try:
        if not path.is_file() or path.stat().st_size > _LARGEST_CODE_FILE:
            return set()
        # As Node reads it: a stray byte that isn't UTF-8 becomes a replacement character.
        text = path.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError) as error:
        logger.debug(
            "agent type scan read no markers from %s: %s", path, type(error).__name__
        )
        return set()
    return _markers(_SCRIPT_COMMENT_OR_STRING.sub(_script_kept, text))


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _may_name_a_tool(path: Path, size: int, left: list[int]) -> bool:
    """Whether a file too big to read, of ``size`` bytes, may name a tool, so leaving it unread
    cuts the scan.

    Its bytes are searched, never decoded or parsed. A Python file may name a tool by a whole
    package name (``_WHOLE_NAMES``: "steelblue" is no "steel"), by the toolkit's name, or by a
    tool marker, which counts only where a ``_MARKER_START`` match starts: "omputer" alone is a
    word in prose. A script is searched for markers only, since a read script contributes
    nothing else (``_markers_in``): a package it imports is declared in its ``package.json``. A Python file whose coding line names a codec not proven safe to search as bytes can
    spell a name its bytes don't show, so it may; so may one whose coding line Python refuses,
    since the codec can be registered at run time before the file is imported. A file that can't
    be cleared may: one over ``_LARGEST_UNREAD_SEARCHED``, over what is ``left`` of the scan's
    ``_UNREAD_SEARCH_TOTAL``, one that can't be read, or a path that isn't a regular file. So may
    a ``package.json``: the packages it lists aren't among these names.
    """
    if path.name == "package.json" or _is_python_manifest(path):
        return True
    if size > _LARGEST_UNREAD_SEARCHED or size > left[0]:
        return True
    try:
        # A link can name a device or a pipe, which reads without end.
        if not path.is_file():
            return True
        with path.open("rb") as handle:
            raw = handle.read(_LARGEST_UNREAD_SEARCHED + 1)
    except (OSError, ValueError):
        return True
    left[0] -= len(raw)
    # It may have grown since its size was taken.
    if len(raw) > _LARGEST_UNREAD_SEARCHED or left[0] < 0:
        return True
    if path.suffix == ".py":
        coding = _coding(raw)
        if coding is None or coding[1].name not in _RAW_SAFE_CODECS:
            return True
    if path.suffix == ".py" and (
        _TOOLKIT.encode() in raw
        or any(name in raw and whole.search(raw) for name, whole in _WHOLE_NAMES_BYTES)
    ):
        return True
    return _MARKER_START_BYTES.search(raw) is not None


def browser_tools_found(source_root: Path | None) -> list[str]:
    """The browser, crawling and computer-use tools the agent's own code uses, by display name.

    Python dependency files aren't read: an agent that uses a tool imports it, and they're where
    dev and test lines live. Config files aren't either: they describe the developer's editor.
    """
    if source_root is None:
        return []
    root = Path(source_root).resolve()
    return list(_scan(root, _signature(root))[0])


def browser_scan(
    source_root: Path | None,
    subfolder: str | None = None,
    reached: list[Path] | None = None,
) -> tuple[list[str], frozenset[str]]:
    """What ``browser_tools_found``, or with ``subfolder`` ``browser_tools_in_agent``, finds, and
    the limits that cut the scan (see ``_tools_in``), from one walk: a second walk would cost the
    conversation the scan's time again.

    Raises ``SubfolderNotFound`` for a folder that can't be used.
    """
    if source_root is None:
        return [], frozenset()
    if not subfolder:
        root = Path(source_root).resolve()
        names, cut = _scan(root, _signature(root))
    else:
        names, cut = _scanned_agent(source_root, subfolder, reached)
    return list(names), cut


def _is_read(path: Path) -> bool:
    return (
        path.name == "package.json"
        or _is_python_manifest(path)
        or path.suffix == ".py"
        or path.suffix in _SCRIPT_SUFFIXES
    )


def _reading_order(path: Path) -> tuple[bool, str]:
    # Python and package.json first: script bundles shouldn't use up the limit before them, and the
    # answer shouldn't depend on the order the disk lists files in.
    return path.suffix in _SCRIPT_SUFFIXES, str(path)


def _signature(root: Path) -> tuple[int, int, int]:
    """What changes when the files a scan reads change: a nested edit, a new checkout or a record.

    Every reopen asks, so records are looked at, not read: a record that starts or stops naming a
    file changes its own size or time. Files a record names count too, which only rescans more.
    The times of every file read are summed, so one file dated ahead can't pin the key; the change
    time is in the sum because a copy that puts a modified time back still moves it.
    """
    times = count = size = 0
    for directory, subdirectories, files in os.walk(root):
        subdirectories[:] = [
            name for name in subdirectories if not _not_the_agent_dir(name, directory)
        ]
        for name in files:
            path = Path(directory, name)
            if name != "RECORD" and (_not_the_agent_file(name) or not _is_read(path)):
                continue
            try:
                info = path.stat()
            except OSError:
                continue
            times += info.st_mtime_ns + info.st_ctime_ns
            count += 1
            size += info.st_size
    return times, count, size


@lru_cache(maxsize=8)
def _scan(
    root: Path, _files: tuple[int, int, int]
) -> tuple[tuple[str, ...], frozenset[str]]:
    """One scan per state of the files: every builder reopen in a process asks again."""
    # Each record read once: the walk keeps the top's rows for the modules there.
    left = [_LARGEST_RECORDS]
    at_top: set[str] = set()
    files = list(_agent_files(root, left, at_top))
    # The record the budget left unread may be the one naming a package unpacked at the top,
    # so no folder there shows the agent wrote it: every import counts as the agent's.
    local = set() if left[0] < 0 else _modules_at_top(root, at_top)
    names, cut = _tools_in(files, local)
    _log_cut(cut)
    return names, frozenset(cut)


def _log_cut(cut: Counter[str]) -> None:
    """One line for a scan's cuts, once the scan has all of them."""
    if cut:
        # Names and counts only: a path can name the customer's business.
        logger.warning(
            "agent type scan cut by %s",
            ", ".join(f"{name} {count}" for name, count in sorted(cut.items())),
        )


def _tools_in(
    paths: Iterable[Path], local: set[str], first: Path | None = None
) -> tuple[tuple[str, ...], Counter[str]]:
    """The browser tools ``paths`` import or name, the files in ``first`` read before the rest:
    the totals below cut the files read last, and the agent's own mustn't be those.

    And the limits that cut the scan, by name and count: each left code unread or unparsed, so
    finding nothing then doesn't say there's nothing, and the reading gets a second look. A file
    that names no tool, or that Python can't decode, isn't one: it can't import what Python
    runs. A file too big to read is searched as bytes to say whether it names one
    (``_may_name_a_tool``), so a large data module that doesn't isn't one either. The caller
    logs the cuts (``_log_cut``), once it has added its own.
    """
    found: set[str] = set()
    imported: set[str] = set()
    # A count, not a flag: the log says how much each limit left unread.
    cut: Counter[str] = Counter()
    scanned = scripts = python = 0
    budget = ParseBudget()
    tokens = TokenBudget()
    escapes = EscapeBudget(reader="browser scan")
    searched = ParseBudget(_LARGEST_RAW_SEARCH)
    unread = [_UNREAD_SEARCH_TOTAL]
    ordered = sorted(
        filter(_is_read, paths),
        key=lambda path: (
            first is not None and not is_within(path, first),
            *_reading_order(path),
        ),
    )
    for at, path in enumerate(ordered):
        size = _file_size(path)
        # Never read as code, so it mustn't use up the limits before the code that is: what its
        # search reads has its own total.
        if size > _largest_read(path):
            if _may_name_a_tool(path, size, unread):
                cut["file_size"] += 1
            continue
        scanned += size
        if scanned > _LARGEST_SCAN:
            cut["scan_total"] += len(ordered) - at
            break
        if path.suffix in _SCRIPT_SUFFIXES:
            scripts += size
            if scripts > _LARGEST_SCRIPT_SCAN:
                cut["script_total"] += 1
                continue
        elif path.suffix == ".py":
            python += size
            if python > _LARGEST_PYTHON_SCAN:
                cut["python_total"] += 1
                continue
        # The tokenizer's known faults are caught in `_python_markers`; this catch is for the ones
        # nobody foresaw.
        try:
            if path.name == "package.json":
                packages = _packages_used(path)
                if packages is None:
                    cut["package_unreadable"] += 1
                else:
                    found |= packages
            elif _is_python_manifest(path):
                packages = _python_manifest_packages(path)
                if packages is None:
                    cut["package_unreadable"] += 1
                else:
                    found |= packages
            elif path.suffix != ".py":
                found |= _markers_in(path)
            elif (
                text := read_module(
                    path,
                    _largest_read(path),
                    _PYTHON_NAMES,
                    undecoded := [],
                    escapes,
                    also := [],
                )
            ) is not None:
                # An import and `python file.py` can read a crafted file two ways: each reading
                # on its own, charged as it's read.
                for reading in (text, *also):
                    markers = _python_markers(reading, tokens, path)
                    if markers is None:
                        cut["token_total"] += 1
                        markers = set()
                    found |= markers
                    if not budget.spend(reading):
                        cut["parse_total"] += 1
                    elif (names := _imports_in(reading, path)) is None:
                        cut["parse_failed"] += 1
                    else:
                        imported |= names
            elif undecoded:
                # A codec refused by name, which Python still runs the file in: the browser
                # packages and tool markers it names, as bytes, count. That leads to a second
                # look, never a refusal on its own. #224 does the same.
                raw = undecoded[0].decode("latin-1")
                named = {name for name in BROWSER_IMPORTS if name in raw}
                if _TOOLKIT in raw:
                    found.add(_TOOLKIT)
                # The regular expressions try each place in the text, so only while the scan's
                # total lasts: 1,023 crafted files held the save 9 s. Past it, a name counts
                # wherever it appears, which can only bring a second look.
                if searched.spend(raw):
                    # Whole names only: "steelers" in a string is no import of steel.
                    named = {name for name in named if _WHOLE_NAMES[name].search(raw)}
                    found |= _markers(raw)
                else:
                    # A tool marker it names then goes unseen.
                    cut["search_total"] += 1
                imported |= named
        except Exception as error:
            # A skipped file may be the agent's main one, and the reading then finds nothing. No
            # trace at any level, since a trace can quote a line of the customer's code; the type
            # only at WARNING, once a scan, since a path can name their business. The count is in
            # the cut line.
            cut["skipped"] += 1
            if cut["skipped"] == 1:
                logger.warning(
                    "agent type scan skipped a file: %s", type(error).__name__
                )
            logger.debug("agent type scan skipped %s: %s", path, type(error).__name__)
            continue
    if escapes.left < 0:
        # A file past the total was searched as bytes, which can miss a name its codec spells.
        cut["decode_total"] = 1
    for name in imported:
        top = name.split(".")[0]
        if top in local:
            continue
        if top in BROWSER_IMPORTS:
            found.add(top)
        elif name.endswith(f".{_TOOLKIT}"):
            found.add(_TOOLKIT)
    return tuple(sorted({name.replace("_", "-") for name in found})), cut


def _files_in(folder: Path) -> list[Path]:
    try:
        return [
            path
            for path in sorted(folder.iterdir())
            if path.is_file() and not path.is_symlink()
        ]
    except OSError:
        return []


def _below_shared(path: Path, folder: Path) -> tuple[str, ...]:
    """The folders holding ``path`` below the deepest one it shares with the agent's folder."""
    held, named = path.parent.parts, folder.parts
    common = 0
    while common < min(len(held), len(named)) and held[common] == named[common]:
        common += 1
    return held[common:]


def _walked(root: Path, subfolder: str) -> tuple[frozenset[Path], bool]:
    """What the agent's folder imports, followed with the save's limits, and whether a budget or
    limit left code it reached unread (the scan's ``import_walk`` cut). A walk a limit stopped
    is logged: what it didn't reach, the save's checks don't see, and bundling's walk, with no
    limit, may. A stop for a name's length or depth, a link, a syntax error or a codec the
    parser refuses is logged but isn't a cut."""
    stopped: list[bool] = []
    limit_cut: list[bool] = []
    found = imported_by_agent(
        root,
        subfolder,
        parse_limit=LARGEST_PARSED_MODULE,
        parse_budget=ParseBudget(_WALKED_PARSED),
        script_budget=ParseBudget(_WALKED_SCRIPTS),
        import_limit=_WALKED_IMPORTS,
        lookup_limit=_WALKED_LOOKUPS,
        stopped=stopped,
        limit_cut=limit_cut,
        search_total=_WALKED_SEARCHED,
        search_file_limit=_LARGEST_UNREAD_SEARCHED,
    )
    if stopped and stopped[0]:
        logger.warning(
            "the save's import walk for %s stopped at its limits or left code unread; "
            "%d files reached",
            subfolder,
            len(found),
        )
    return found, bool(limit_cut and limit_cut[0])


def code_the_agent_reaches_wide(
    source_root: Path, subfolder: str
) -> tuple[list[Path], bool]:
    """Files outside the agent's folder reached using bundling's wider import walk defaults.

    Returns ``(reached, walk_cut)`` where ``walk_cut`` is True when a walk limit left
    code unread.
    """
    root = Path(source_root).resolve()
    folder = agent_folder(root, subfolder)
    above = [
        path
        for parent in folder.parents
        if is_within(parent, root)
        for path in _files_in(parent)
        if not _not_the_agent_file(path.name)
    ]
    limit_cut: list[bool] = []
    walked = sorted(
        imported_by_agent(
            root,
            subfolder,
            parse_limit=LARGEST_PARSED_MODULE,
            parse_budget=ParseBudget(_WALKED_PARSED * 4),
            script_budget=ParseBudget(_WALKED_SCRIPTS * 4),
            import_limit=_WALKED_IMPORTS * 4,
            lookup_limit=_WALKED_LOOKUPS * 4,
            limit_cut=limit_cut,
            search_total=_WALKED_SEARCHED * 2,
            search_file_limit=_LARGEST_UNREAD_SEARCHED,
        )
    )
    return [*above, *walked], bool(limit_cut and limit_cut[0])


def code_the_agent_reaches(source_root: Path, subfolder: str) -> list[Path]:
    """The files outside the agent's folder that its code runs: the files directly above it,
    less test helpers, and everything its imports lead to, as the credential scan reads them
    (test-named and unpacked packages included, which the browser-tool scan leaves out). It runs
    that scan; the save reuses the scan it already ran.

    Raises ``SubfolderNotFound`` for a folder that can't be used.
    """
    reached: list[Path] = []
    browser_tools_in_agent(source_root, subfolder, reached)
    return reached


def browser_tools_in_agent(
    source_root: Path, subfolder: str, reached: list[Path] | None = None
) -> list[str]:
    """What one agent of a repository uses: its folder, what it imports, and the files directly
    in the folders above it. A sibling's browser tool says nothing about this agent.

    Given ``reached``, it's filled with the files outside the folder the agent reaches: those
    above it, and every file its imports lead to, filtered or not, so another scan can read them
    without walking the imports again.

    Raises ``SubfolderNotFound`` for a folder that can't be used.
    """
    return list(_scanned_agent(source_root, subfolder, reached)[0])


def _scanned_agent(
    source_root: Path, subfolder: str, reached: list[Path] | None
) -> tuple[tuple[str, ...], frozenset[str]]:
    """``browser_tools_in_agent``'s scan, and the limits that cut it. The walk's own stops aren't
    among them, except ``import_walk`` when a budget or limit left code unread; the walk's other
    stops are logged by ``_walked``."""
    root = Path(source_root).resolve()
    folder = agent_folder(root, subfolder)
    above = [
        path
        for parent in folder.parents
        if is_within(parent, root)
        for path in _files_in(parent)
        if not _not_the_agent_file(path.name)
    ]
    # An import the agent wrote says this code is its own, whatever the folder is called, unless
    # it's a test helper or someone else's package, unpacked beside the agent or above it. One
    # record budget for every folder, each folder's records read once, and rows kept as pip
    # wrote them, relative to that folder: a Path for each row cost ten times as much, and a
    # budget for each folder let a deep folder read many times the limit.
    left = [_RECORDS_AT_AND_ABOVE]
    # Nearest first.
    rows_of = {
        parent: _unpacked_at_top(parent, left)
        for parent in (
            folder,
            *(parent for parent in folder.parents if is_within(parent, root)),
        )
    }
    holding = [(parent, rows) for parent, rows in rows_of.items() if rows]

    def unpacked(path: Path) -> bool:
        # The nearest few folders holding the file, as _agent_files checks: a crafted chain of
        # them would cost its depth for each of thousands of files.
        nearest = 0
        for parent, rows in holding:
            if is_within(path, parent):
                below = path.parts[len(parent.parts) :]
                # A record names files, so the file's own row is the one to find: one join per
                # folder, where every prefix cost a join each.
                if "/".join(below) in rows:
                    return True
                nearest += 1
                if nearest == _NEAREST_RECORD_FOLDERS:
                    break
        return False

    reached_files, walk_cut = _walked(root, subfolder)
    walked = sorted(reached_files)
    shared = [
        path
        for path in walked
        if not _not_the_agent_file(path.name)
        and not unpacked(path)
        # Only the folders the agent reaches it through: a whole repository under `e2e/` is
        # still the agent's own code.
        and not any(
            _TEST_FOLDER.fullmatch(part.lower()) for part in _below_shared(path, folder)
        )
    ]
    local = _modules_at_top(folder, rows_of[folder]) | _modules_at_top(
        root, rows_of[root]
    )
    if left[0] < 0:
        # Records left unread can't say a package there is installed, not the customer's, and no
        # read order keeps both the folder's and the root's whole: so every import counts, as in
        # the scan with no folder. A browser one is found, which leads to a second look at the
        # model's reading, not a refusal.
        local = set()
    if reached is not None:
        # Everything the walk followed, as the credential scan reads it: a test-named package the
        # agent imports still runs. The files above stay filtered: a root
        # conftest.py isn't the agent's code.
        reached[:] = [*above, *walked]
    # A shared script's dependencies are declared in its package, at or above it.
    manifests = [
        parent / "package.json"
        for path in shared
        if path.suffix != ".py"
        for parent in path.parents
        if is_within(parent, root) and (parent / "package.json").is_file()
    ]
    names, cut = _tools_in(
        dict.fromkeys((*_agent_files(folder), *above, *shared, *manifests)),
        local,
        folder,
    )
    if walk_cut:
        # A budget or limit left code the walk reached unread, so what it would have led to is
        # unknown.
        cut["import_walk"] += 1
    _log_cut(cut)
    return names, frozenset(cut)


def modality_text(value: Any) -> str:
    """The modality as text to compare, with a list's items one per line."""
    if isinstance(value, list):
        value = "\n".join(str(item) for item in value)
    return "" if value is None else str(value).strip().lower()


def is_browser(text: str) -> bool:
    """Whether the reading names any of the three kinds a conversation agent is not."""
    return bool(reading_kind(text))


def reading_kind(text: str) -> str:
    """The kind the reading names: ``computer_use``, ``crawler``, ``browser``, or "" for a
    conversation. Whole list items only: free text such as "not a browser" names none. Where a
    reading names more than one, a refused kind wins, then ``computer_use`` (superset of browser)."""
    items = set(text.split("\n"))
    for kind in (*REFUSED_KINDS, *SUPPORTED_WORK_KINDS):
        if items & set(_KIND_ANSWERS[kind]):
            return kind
    return ""


def tool_kind(name: str) -> str:
    """The kind a tool the code check found belongs to."""
    if name in COMPUTER_USE_TOOLS:
        return COMPUTER_USE
    if name in CRAWLER_TOOLS:
        return CRAWLER
    return BROWSER


def tools_of(kind: str, found: Sequence[str]) -> list[str]:
    return [name for name in found if tool_kind(name) == kind]


def decide(
    claimed: Any,
    found: Sequence[str],
    *,
    looked_again: bool,
    cut: frozenset[str] = frozenset(),
) -> Literal["refuse", "second_look", "keep"]:
    """What the model read against what the code check found. A reading of any of the three kinds
    always gets one more look first, and so does a reading the check disagrees with, or one it
    couldn't check all of (``cut``, the limits that stopped it); the answer then stands: a
    computer-use or crawler reading is refused, and a browser reading is kept."""
    kind = reading_kind(modality_text(claimed))
    if kind:
        # Never at once: what was found can be a dev dependency or a helper script of a chat
        # agent, and a refusal can't be retried.
        if not looked_again:
            return "second_look"
        return "refuse" if kind in REFUSED_KINDS else "keep"
    # A cut is never a refusal: a limit reached on an honest repository says nothing of its job.
    return "second_look" if (found or cut) and not looked_again else "keep"


SECOND_LOOK_READ = "second_look_read"
# Shared by both cut texts, which must say the same of the check.
_CHECK_STOPPED = (
    "the code check stopped before reading all of the agent's code (it holds more than the check "
    "reads, or a file it couldn't read), so it can't say whether a browser, crawling or "
    "computer-use tool is used"
)


class SecondLook:
    """The second looks of one reading, across its submissions.

    The model gets one more look before any refusal, and wherever it and the code check disagree;
    its next answer stands. Each look gives a value to send back: calls in one model message run before the model
    reads any answer, together or one after another, so a call holding the value is the only one
    known to have read it.
    """

    def __init__(
        self, *, browser_stood: bool = False, env_need_stood: str = ""
    ) -> None:
        self._receipts: set[str] = set()
        # Whether the latest look has had no value back yet. A model that never sends one back
        # must still be able to answer, or every submission earns another look until the turns run
        # out.
        self._unanswered = False
        # The kind of the answer a value came back on ("" for a conversation), once one has.
        self._answered: str | None = None
        # Whether a browser or computer_use answer stands (in this reading, or in the contract it
        # starts over). Both are saved as chat with an environment_need, so a later chat answer
        # would quietly take the browser/desktop away: that answer gets a look of its own first,
        # and only the values of looks given since count (``_since_browser``).
        stood_kind = env_need_stood or (BROWSER if browser_stood else "")
        self._env_need_stood: str = stood_kind
        self._browser_stood = bool(stood_kind)
        self._since_browser: set[str] | None = set() if stood_kind else None

    @property
    def given(self) -> bool:
        """Whether a look has gone out. A call takes this as it starts, before waiting on the
        scan: one already running when a look went out hasn't read it."""
        return bool(self._receipts)

    def verdict(
        self,
        claimed: str,
        receipt: Any,
        found: Sequence[str],
        *,
        given_before: bool,
        cut: frozenset[str] = frozenset(),
    ) -> Literal["refuse", "second_look", "keep"]:
        # A call holding a value read a look, so its answer stands. Without one, the call after a
        # look that no value came back for is taken as the answer. Once a value came back, a call
        # without one that reads the same kind stands too; one that reads otherwise may have run
        # beside that answer unread, so it gets a look of its own. A value that came back on a
        # refused kind stopped every later call.
        kind = reading_kind(claimed)
        current = self._receipts if self._since_browser is None else self._since_browser
        read_it = isinstance(receipt, str) and receipt in current
        if read_it:
            self._unanswered = False
            self._answered = kind
        same_answer = self._answered == kind
        looked_again = read_it or (given_before and (self._unanswered or same_answer))
        if self._browser_stood and not kind and not looked_again:
            return "second_look"
        decision = decide(claimed, found, looked_again=looked_again, cut=cut)
        if decision == "keep" and kind in SUPPORTED_WORK_KINDS:
            # The browser/desktop answer stands. The looks before it are answered and their values
            # spent, so a later answer of another kind needs a look given after this one.
            self._env_need_stood = kind
            self._browser_stood = True
            self._answered = kind
            self._unanswered = False
            self._since_browser = set()
        elif decision == "keep" and not kind:
            self._env_need_stood = ""
            self._browser_stood = False
        return decision

    def issue(
        self,
        claimed: str,
        found: Sequence[str],
        receipt: str,
        *,
        cut: frozenset[str] = frozenset(),
    ) -> str:
        """The look's text, with ``receipt`` as the value to send back."""
        if self._env_need_stood == COMPUTER_USE and not reading_kind(claimed):
            earlier = (
                " An earlier answer of this reading recorded computer_use, saved as a chat agent "
                "that needs a desktop; this answer takes the desktop away."
            )
        elif self._browser_stood and not reading_kind(claimed):
            earlier = (
                " An earlier answer of this reading recorded browser, saved as a chat agent that "
                "needs a browser; this answer takes the browser away."
            )
        else:
            earlier = ""
        self._receipts.add(receipt)
        if self._since_browser is not None:
            self._since_browser.add(receipt)
        self._unanswered = True
        return (
            f"{self.prompt(claimed, found, cut=cut)}{earlier} When you submit again, set "
            f'{SECOND_LOOK_READ} to "{receipt}", which shows you read this.'
        )

    @staticmethod
    def prompt(
        claimed: str, found: Sequence[str], *, cut: frozenset[str] = frozenset()
    ) -> str:
        # What was found already says what to decide, cut or not, so its text is the same.
        kind = reading_kind(claimed)
        if found:
            others = _other_kinds(kind, found)
            evidence = f"the source uses {', '.join(found)}" + (
                f" ({others})" if others else ""
            )
            helper = " A chat or voice agent can list one for its tests or use one in a helper script."
        elif cut:
            # Nothing found in code left unread isn't nothing found.
            evidence = _CHECK_STOPPED
            helper = (
                " A chat or voice agent can use one in its tests or a helper script."
            )
        else:
            evidence = (
                "no browser, crawling or computer-use tool was found in the source"
            )
            helper = ""
        if kind:
            return (
                f"second-look: you recorded modality {kind}, {_WHAT_IT_DOES[kind]}, and "
                f"{evidence}.{helper} Does a person come to this agent for a conversation, or to "
                "have it carry out work? For a conversation, submit again as chat or voice. If "
                f"its main job is carrying out work: {_WORK} {_DECIDE}"
            )
        if found:
            helper = ""
        lead = "If that's a helper and a" if found else "If a"
        return (
            f"second-look: you recorded modality {claimed or 'chat'}, and {evidence}.{helper} "
            f"{lead} person comes to this agent for a conversation, submit again as is. If its "
            f"main job is carrying out work instead: {_WORK} {_DECIDE}"
        )


_WHAT_IT_DOES = {
    BROWSER: (
        "which runs this agent in an environment that gives it a browser and a list of sites "
        "or a local world"
    ),
    COMPUTER_USE: (
        "which runs this agent in a desktop environment (Linux screen, mouse, keyboard, and browser)"
    ),
    CRAWLER: "which stops this build as not supported",
}
_WORK = (
    "by driving a web browser with a browser library, submit again as browser; through a screen "
    "(pixels, mouse and keyboard), as computer_use; by fetching pages by rule with no model "
    "choosing each step, as crawler. crawler stops this build as not supported."
)
_DECIDE = "Decide this from the source; don't ask anyone."


_TOOLS_OF = {
    BROWSER: "browser libraries",
    COMPUTER_USE: "tools that act through a screen",
    CRAWLER: "crawling tools",
}


def _other_kinds(kind: str, found: Sequence[str]) -> str:
    """Which kind each found tool belongs to, said only where some differ from the reading (for a
    conversation, from a browser agent: browser libraries alone need no telling apart)."""
    groups = [
        (other, tools_of(other, found)) for other in (BROWSER, COMPUTER_USE, CRAWLER)
    ]
    groups = [(other, names) for other, names in groups if names]
    if all(other == (kind or BROWSER) for other, _ in groups):
        return ""
    return "; ".join(
        f"{', '.join(names)}: {_TOOLS_OF[other]}" for other, names in groups
    )


_REFUSED_JOB = {
    COMPUTER_USE: "operating a computer through its screen",
    CRAWLER: "crawling sites by rule",
}


def agent_type_failure(found: Sequence[str], kind: str = CRAWLER) -> HarnessFailure:
    """The refusal of an unsupported agent kind (crawler). ``found`` is every tool the check found."""
    job = _REFUSED_JOB[kind]
    if found:
        message = (
            f"This agent's main job is {job} (found: {', '.join(found)}). Crawler agents "
            "are not supported yet."
        )
    else:
        message = f"This agent's main job was read as {job}. Crawler agents are not supported yet."
    return HarnessFailure(
        domain=FailureDomain.AGENT,
        stage=HarnessStage.UNDERSTANDING_AGENT,
        code=AGENT_TYPE_UNSUPPORTED,
        message=message,
        retryable=False,
        details={"agent_type": kind, "tools": list(found)},
    )


def failure_message(output: Path) -> str:
    """The message of the failure a build left in ``output``, or nothing if it can't be read."""
    try:
        failure = json.loads((Path(output) / FAILURE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return ""
    message = failure.get("message") if isinstance(failure, dict) else None
    return message if isinstance(message, str) else ""
