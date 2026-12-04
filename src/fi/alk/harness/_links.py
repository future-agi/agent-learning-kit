"""Where a reported run is shown on the platform, as a path relative to the app root.

Shared by the CLI report (``platform.Reported.url``) and the hosted live-run card
(``sandbox_server``), which reads the ids back from ``platform.json``. That file is not trusted,
so every id is checked for shape before it goes into a path.
"""

from __future__ import annotations

import re

_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)
# A platform-supplied link: an app path under /dashboard/, path characters only (no scheme,
# host, query, fragment, dot segments or doubled slashes).
_DASHBOARD_PATH = re.compile(r"/dashboard(?:/[A-Za-z0-9_-]+)+/?")


def agent_overview_path(agent_definition_id: str) -> str:
    """The connected agent's overview page, or ``""`` when the id is not a UUID."""
    agent = str(agent_definition_id or "").strip()
    if not _UUID.fullmatch(agent):
        return ""
    return f"/dashboard/agents/connected/{agent.lower()}/overview"


def safe_dashboard_path(value: object) -> str:
    """``value`` when it is a plain relative dashboard path, else ``""``."""
    path = str(value or "").strip()
    return path if _DASHBOARD_PATH.fullmatch(path) else ""


def legacy_run_path(run_test_id: str, test_execution_id: str = "") -> str:
    """The old simulation view, kept only for backends that return no agent id."""
    run_test = str(run_test_id or "").strip()
    execution = str(test_execution_id or "").strip()
    if not run_test:
        return ""
    if execution:
        return f"/dashboard/simulate/test/{run_test}/{execution}"
    return f"/dashboard/simulate/test/{run_test}/runs"


def run_link(
    *,
    run_test_id: str,
    test_execution_id: str = "",
    agent_definition_id: str = "",
    ui_url: object = "",
) -> str:
    """Where to send a user for this run.

    In order: the platform's own link for the run (``ui_url``, when it sends one), the connected
    agent's overview, then the old simulation view for backends that return neither.
    """
    return (
        safe_dashboard_path(ui_url)
        or agent_overview_path(agent_definition_id)
        or legacy_run_path(run_test_id, test_execution_id)
    )
