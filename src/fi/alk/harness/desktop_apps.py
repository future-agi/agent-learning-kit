"""Inventory of GUI applications installed in the hosted desktop sandbox.

Pure standard-library data and text-matching helpers shared by scenario world
grounding, authoring validation, and E2B desktop template certification.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class DesktopApp:
    """One desktop application available in ``Dockerfile.hosted``."""

    label: str
    binary: str
    how: str
    needs_browser_site: bool = False


DESKTOP_APPS: tuple[DesktopApp, ...] = (
    DesktopApp(
        label="Chromium web browser",
        binary="alk-chromium",
        how=(
            "already open at start when the environment declares a browser site "
            "(never launch a second browser)"
        ),
        needs_browser_site=True,
    ),
    DesktopApp(
        label="Workspace Terminal (xterm)",
        binary="xterm",
        how=(
            "open at start on desktop-only worlds; "
            "launch from the desktop menu or shell"
        ),
        needs_browser_site=False,
    ),
    DesktopApp(
        label="Mousepad text editor",
        binary="mousepad",
        how=(
            "launch from Workspace Terminal (`mousepad <file>`) or the application menu"
        ),
        needs_browser_site=False,
    ),
    DesktopApp(
        label="PCManFM file manager",
        binary="pcmanfm",
        how="launch from Workspace Terminal (`pcmanfm`) or the application menu",
        needs_browser_site=False,
    ),
)

# Opt-in desktop apps launched via `DesktopConfig.app`; promoted into `DESKTOP_APPS`
# once A-D8 adds the binary to `Dockerfile.hosted` (maintaining static parity in Wave 1).
INKSCAPE_APP = DesktopApp(
    label="Inkscape vector editor",
    binary="inkscape",
    how="already open at start on Inkscape design worlds (`inkscape design.svg`)",
    needs_browser_site=False,
)

OPTIONAL_DESKTOP_APPS: tuple[DesktopApp, ...] = (INKSCAPE_APP,)


_APP_ACTION_VERB = r"(?:open|launch|start|run|use|click|switch\s+to|in)"

_MISSING_APP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("firefox", re.compile(r"\bfirefox\b", re.IGNORECASE)),
    ("mozilla", re.compile(r"\bmozilla\b", re.IGNORECASE)),
    ("google chrome", re.compile(r"\bgoogle chrome\b", re.IGNORECASE)),
    ("microsoft edge", re.compile(r"\bmicrosoft edge\b", re.IGNORECASE)),
    (
        "safari",
        re.compile(
            rf"(?:\bapple\s+safari\b|\bsafari\s+(?:web\s+)?(?:browser|app|window|icon)\b|\b{_APP_ACTION_VERB}\s+(?:the\s+)?safari\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "brave",
        re.compile(
            rf"(?:\bbrave\s+(?:web\s+)?(?:browser|app|window|icon)\b|\b{_APP_ACTION_VERB}\s+(?:the\s+)?brave\s+(?:browser|app)\b)",
            re.IGNORECASE,
        ),
    ),
    ("libreoffice", re.compile(r"\blibreoffice\b", re.IGNORECASE)),
    ("openoffice", re.compile(r"\bopenoffice\b", re.IGNORECASE)),
    (
        "excel",
        re.compile(
            rf"(?:\bmicrosoft\s+excel\b|\bexcel\s+(?:app|application|spreadsheet|workbook|window|icon)\b|\b{_APP_ACTION_VERB}\s+(?:the\s+)?excel\b)",
            re.IGNORECASE,
        ),
    ),
    ("microsoft word", re.compile(r"\bmicrosoft word\b", re.IGNORECASE)),
    (
        "outlook",
        re.compile(
            rf"(?:\bmicrosoft\s+outlook\b|\boutlook\s+(?:app|application|mail|email|client|calendar|window|icon)\b|\b{_APP_ACTION_VERB}\s+(?:the\s+)?outlook\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "thunderbird",
        re.compile(
            rf"(?:\bmozilla\s+thunderbird\b|\bthunderbird\s+(?:app|application|mail|email|client|window|icon)\b|\b{_APP_ACTION_VERB}\s+(?:the\s+)?thunderbird\b)",
            re.IGNORECASE,
        ),
    ),
    ("gedit", re.compile(r"\bgedit\b", re.IGNORECASE)),
    (
        "nautilus",
        re.compile(
            rf"(?:\bgnome\s+nautilus\b|\bnautilus\s+(?:app|file\s+manager|files|window|icon)\b|\b{_APP_ACTION_VERB}\s+(?:the\s+)?nautilus\b)",
            re.IGNORECASE,
        ),
    ),
    ("gnome-terminal", re.compile(r"\bgnome[-\s]terminal\b", re.IGNORECASE)),
    ("konsole", re.compile(r"\bkonsole\b", re.IGNORECASE)),
    ("vs code", re.compile(r"\bvs code\b", re.IGNORECASE)),
    ("vscode", re.compile(r"\bvscode\b", re.IGNORECASE)),
    ("gimp", re.compile(r"\bgimp\b", re.IGNORECASE)),
)


_BROWSER_APP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("alk-chromium", re.compile(r"\balk-chromium\b", re.IGNORECASE)),
    ("chromium", re.compile(r"(?<![A-Za-z0-9_-])chromium\b", re.IGNORECASE)),
    ("web browser", re.compile(r"\bweb browsers?\b", re.IGNORECASE)),
    ("browser", re.compile(r"(?<!file )(?<!web )\bbrowsers?\b", re.IGNORECASE)),
)


def installed_apps(*, has_browser_site: bool, app: str = "") -> tuple[DesktopApp, ...]:
    """Return the desktop apps available in this sandbox configuration."""
    base = (
        DESKTOP_APPS
        if has_browser_site
        else tuple(entry for entry in DESKTOP_APPS if not entry.needs_browser_site)
    )
    selected = str(app or "").strip().lower()
    if selected:
        extras = tuple(
            entry
            for entry in OPTIONAL_DESKTOP_APPS
            if entry.binary.lower() == selected and entry not in base
        )
        return base + extras
    return base


def missing_app_mentions(text: str) -> list[str]:
    """Return commonly invented, uninstalled desktop app names mentioned in ``text``."""
    if not text:
        return []
    normalized = " ".join(text.split())
    if not normalized:
        return []
    return [
        name
        for name, pattern in _MISSING_APP_PATTERNS
        if pattern.search(normalized) is not None
    ]


def browser_app_mentions(text: str) -> list[str]:
    """Return browser/Chromium mentions in ``text`` for desktop-only validation."""
    if not text:
        return []
    normalized = " ".join(text.split())
    if not normalized:
        return []
    return [
        name
        for name, pattern in _BROWSER_APP_PATTERNS
        if pattern.search(normalized) is not None
    ]
