"""Reference Desktop CUA tasks and verifier-side graders (``desktop_cua`` pack).

Portions adapted from FineEnvs ``00-environments-101/envs/desktop`` (Apache-2.0).

Defines the 3 reference Desktop CUA evaluation tasks (0 train / 3 eval):
1. ``desktop-firefox-1`` (``firefox``, settle 5000 ms, expected ``"Example Domain"``):
   served from a zero-egress local ``example.test`` HTML fixture and verified via
   the door's browser title/DOM/URL query.
2. ``desktop-terminal-2`` (``xfce4-terminal``, settle 2000 ms, expected ``"hello-rl"``):
   verified by reading the workspace output file requested by the task.
3. ``desktop-calc-3`` (``libreoffice-calc``, settle 5000 ms, expected ``"68"``):
   verified by parsing cell ``C1`` from the saved ``.ods`` spreadsheet using
   pure-Python ``zipfile`` + ``defusedxml`` (offline, zero external dependencies).

Security invariants:
- NO self-reported reward: calling ``terminate(status="success")`` NEVER awards
  reward ``1.0``. Every task is scored strictly from verifier-side evidence via
  ``Decision`` / ``reward_for`` (``terminal_verdict.py``).
- NO external network egress: ``desktop-firefox-1`` uses a loopback-only
  ``example.test`` fixture server and rejects non-allowlisted URLs (including
  external origins, ``data:``, and ``file:`` URLs).
- NO ``run_command``: arbitrary shell execution stays excluded from the desktop door.
- Workspace file checks refuse symlinks (``O_NOFOLLOW``), path traversal, and
  oversized payloads / ZIP bombs.
"""

from __future__ import annotations

import io
import math
import os
import re
import stat
import threading
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from xml.sax.saxutils import escape as _xml_escape

from defusedxml import ElementTree as DefusedET

from .terminal_verdict import Decision, Status, reward_for

DESKTOP_CUA_PACK_ID = "desktop_cua"
DESKTOP_CUA_SPLITS: Mapping[str, int] = {"train": 0, "eval": 3}
DESKTOP_CUA_RESOLUTION: tuple[int, int] = (1024, 768)

EXAMPLE_TEST_HOST = "example.test"
EXAMPLE_TEST_URL = f"http://{EXAMPLE_TEST_HOST}/"
EXAMPLE_TEST_ALLOWLISTED_HOSTS: frozenset[str] = frozenset(
    {EXAMPLE_TEST_HOST, "127.0.0.1", "localhost"}
)
EXAMPLE_TEST_HTML = (
    "<!doctype html>\n"
    '<html lang="en">\n'
    "<head>\n"
    '  <meta charset="utf-8">\n'
    "  <title>Example Domain</title>\n"
    "</head>\n"
    "<body>\n"
    "  <main>\n"
    "    <h1>Example Domain</h1>\n"
    "    <p>This locally served fixture domain is for offline CUA evaluation.</p>\n"
    "  </main>\n"
    "</body>\n"
    "</html>\n"
)

TERMINAL_OUTPUT_FILENAME = "terminal_output.txt"
CALC_OUTPUT_FILENAME = "calc_result.ods"
CALC_TARGET_CELL = "C1"

MAX_WORKSPACE_TEXT_BYTES = 1 * 1024 * 1024  # 1 MiB
MAX_ODS_ARCHIVE_BYTES = 5 * 1024 * 1024  # 5 MiB
MAX_ODS_CONTENT_XML_BYTES = 5 * 1024 * 1024  # 5 MiB

_ODF_OFFICE_NS = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
_ODF_TABLE_NS = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
_ODF_TEXT_NS = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"

_CELL_REF_RE = re.compile(r"^\$?([A-Za-z]{1,4})\$?([1-9][0-9]{0,5})$")
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


@dataclass(frozen=True)
class DesktopCuaTask:
    """One reference Desktop CUA task definition with held-out verifier spec."""

    task_id: str
    app: str
    launch_command: str
    settle_ms: int
    instruction: str
    expected_output: str
    verifier_kind: str
    verifier_config: Mapping[str, Any]
    pack_id: str = DESKTOP_CUA_PACK_ID
    split: str = "eval"
    resolution: tuple[int, int] = DESKTOP_CUA_RESOLUTION

    def to_agent_dict(self) -> dict[str, Any]:
        """Return agent-visible task fields only (no verifier config or expected_output)."""
        return {
            "task_id": self.task_id,
            "pack_id": self.pack_id,
            "split": self.split,
            "app": self.app,
            "settle_ms": int(self.settle_ms),
            "resolution": [int(self.resolution[0]), int(self.resolution[1])],
            "instruction": self.instruction,
        }


@dataclass(frozen=True)
class DesktopTaskVerification:
    """Verifier-side outcome for a Desktop CUA task (never self-reported)."""

    task_id: str
    verifier_kind: str
    passed: bool
    decision: Decision
    reward: float | None
    reason: str
    evidence: Mapping[str, Any]


DESKTOP_CUA_TASKS: tuple[DesktopCuaTask, ...] = (
    DesktopCuaTask(
        task_id="desktop-firefox-1",
        app="firefox",
        launch_command="firefox",
        settle_ms=5000,
        instruction=(
            f"Open the Firefox URL bar, navigate to {EXAMPLE_TEST_URL}, and confirm "
            "the page displays 'Example Domain'. Call terminate(status='success') "
            "once 'Example Domain' is visible on the page."
        ),
        expected_output="Example Domain",
        verifier_kind="browser_dom_title",
        verifier_config={
            "url": EXAMPLE_TEST_URL,
            "allowlisted_hosts": tuple(sorted(EXAMPLE_TEST_ALLOWLISTED_HOSTS)),
            "expected_title": "Example Domain",
            "expected_dom_text": "Example Domain",
        },
    ),
    DesktopCuaTask(
        task_id="desktop-terminal-2",
        app="xfce4-terminal",
        launch_command="xfce4-terminal",
        settle_ms=2000,
        instruction=(
            "In xfce4-terminal, run `echo hello-rl > terminal_output.txt` inside your "
            "workspace directory and confirm 'hello-rl' was written. Call "
            "terminate(status='success') once finished."
        ),
        expected_output="hello-rl",
        verifier_kind="workspace_file_contains",
        verifier_config={
            "filename": TERMINAL_OUTPUT_FILENAME,
            "expected_substring": "hello-rl",
        },
    ),
    DesktopCuaTask(
        task_id="desktop-calc-3",
        app="libreoffice-calc",
        launch_command="libreoffice --calc",
        settle_ms=5000,
        instruction=(
            "In LibreOffice Calc: click cell A1 and type 23, press Tab, type 45, "
            "press Tab, then type =A1+B1 and press Enter so cell C1 evaluates to 68. "
            "Save the spreadsheet as calc_result.ods in your workspace directory "
            "before calling terminate(status='success')."
        ),
        expected_output="68",
        verifier_kind="ods_cell_value",
        verifier_config={
            "filename": CALC_OUTPUT_FILENAME,
            "cell": CALC_TARGET_CELL,
            "expected_value": "68",
        },
    ),
)

_TASKS_BY_ID: Mapping[str, DesktopCuaTask] = {t.task_id: t for t in DESKTOP_CUA_TASKS}


def desktop_cua_splits() -> dict[str, int]:
    """Return split counts for the ``desktop_cua`` reference pack (0 train / 3 eval)."""
    return dict(DESKTOP_CUA_SPLITS)


def list_desktop_cua_tasks(split: str | None = None) -> list[DesktopCuaTask]:
    """List reference Desktop CUA tasks, optionally filtered by split."""
    if split is None:
        return list(DESKTOP_CUA_TASKS)
    return [t for t in DESKTOP_CUA_TASKS if t.split == split]


def get_desktop_cua_task(task_id: str) -> DesktopCuaTask:
    """Look up a reference Desktop CUA task by ID."""
    task = _TASKS_BY_ID.get(str(task_id))
    if task is None:
        raise KeyError(f"unknown desktop_cua task_id: {task_id!r}")
    return task


# --- Local zero-egress fixture server for desktop-firefox-1 --------------------------


class LocalExampleTestServer:
    """Loopback-only HTTP server serving the offline ``example.test`` HTML fixture."""

    def __init__(self, html: str = EXAMPLE_TEST_HTML) -> None:
        self._html_bytes = html.encode("utf-8")
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._port: int | None = None

    @property
    def port(self) -> int:
        if self._port is None:
            raise RuntimeError("LocalExampleTestServer has not been started")
        return self._port

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    @property
    def host_overrides(self) -> dict[str, str]:
        return {EXAMPLE_TEST_HOST: f"127.0.0.1:{self.port}"}

    def start(self) -> str:
        if self._server is not None:
            return self.url
        body = self._html_bytes

        class _Handler(BaseHTTPRequestHandler):
            timeout = 10.0

            def log_message(self, *_args: object) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                clean_path = self.path.split("?", 1)[0]
                if clean_path in ("/", "/index.html"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    try:
                        self.wfile.write(body)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                else:
                    msg = b"Not Found\n"
                    self.send_response(404)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(msg)))
                    self.end_headers()
                    try:
                        self.wfile.write(msg)
                    except (BrokenPipeError, ConnectionResetError):
                        pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._port = int(self._server.server_address[1])
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="alk-example-test-http",
            daemon=True,
        )
        self._thread.start()
        return self.url

    def close(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except OSError:
                pass
            self._server = None
            self._port = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def __enter__(self) -> LocalExampleTestServer:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


# --- Safe workspace file reading -----------------------------------------------------


def _read_workspace_file_bounded(
    workspace_dir: Path, filename: str, *, max_bytes: int
) -> tuple[bytes | None, str | None]:
    """Read a regular, non-symlink file directly inside ``workspace_dir`` safely.

    Returns ``(data, None)`` on success, ``(None, error_reason)`` when missing or invalid.
    """
    if not _SAFE_FILENAME_RE.fullmatch(filename):
        return None, f"unsafe workspace filename: {filename!r}"
    ws = Path(workspace_dir)
    if not ws.is_dir():
        return None, "workspace directory does not exist"

    target = ws / filename
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(str(target), flags)
    except FileNotFoundError:
        return None, f"expected workspace file {filename!r} not found"
    except OSError as exc:
        return None, f"unable to open workspace file {filename!r}: {exc}"

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, f"workspace path {filename!r} is not a regular file"
        if st.st_size > max_bytes:
            return None, f"workspace file {filename!r} exceeds {max_bytes} byte cap"
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65_536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None, f"workspace file {filename!r} exceeded {max_bytes} byte cap during read"
            chunks.append(chunk)
        return b"".join(chunks), None
    finally:
        os.close(fd)


# --- Pure-Python offline .ods cell parser & builder ----------------------------------


def parse_a1_cell_ref(cell_ref: str) -> tuple[int, int]:
    """Parse an A1-style cell coordinate (e.g. ``'C1'``) into 0-based ``(row, col)``."""
    match = _CELL_REF_RE.fullmatch(str(cell_ref or "").strip())
    if not match:
        raise ValueError(f"invalid cell reference: {cell_ref!r}")
    col_letters, row_digits = match.group(1).upper(), match.group(2)
    col_idx = 0
    for ch in col_letters:
        col_idx = col_idx * 26 + (ord(ch) - ord("A") + 1)
    return int(row_digits) - 1, col_idx - 1


def _parse_repeat_count(raw: str | None) -> int:
    if not raw:
        return 1
    try:
        val = int(raw)
    except ValueError:
        return 1
    return max(1, val)


def _normalize_numeric_string(raw: str) -> str:
    stripped = raw.strip()
    if not stripped:
        return ""
    try:
        num = float(stripped)
    except ValueError:
        return stripped
    if math.isfinite(num) and num.is_integer():
        return str(int(num))
    return stripped


def read_ods_cell_value(
    ods_source: Path | bytes,
    *,
    cell: str = CALC_TARGET_CELL,
    sheet_index: int = 0,
    max_xml_bytes: int = MAX_ODS_CONTENT_XML_BYTES,
) -> dict[str, Any]:
    """Extract a cell's text, numeric value, and optional formula from an ``.ods`` file.

    Uses stdlib ``zipfile`` + ``defusedxml.ElementTree`` strictly offline (no LibreOffice
    subprocess required, XXE/DTD-safe, and bounded against ZIP bombs).
    """
    target_row, target_col = parse_a1_cell_ref(cell)
    if sheet_index < 0:
        raise ValueError(f"sheet_index must be >= 0, got {sheet_index}")

    if isinstance(ods_source, (bytes, bytearray)):
        if len(ods_source) > MAX_ODS_ARCHIVE_BYTES:
            raise ValueError(f".ods archive exceeds {MAX_ODS_ARCHIVE_BYTES} byte cap")
        zf_input: Any = io.BytesIO(ods_source)
    else:
        path = Path(ods_source)
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"invalid .ods file path: {path}")
        if path.stat().st_size > MAX_ODS_ARCHIVE_BYTES:
            raise ValueError(f".ods archive exceeds {MAX_ODS_ARCHIVE_BYTES} byte cap")
        zf_input = path

    try:
        with zipfile.ZipFile(zf_input, "r") as zf:
            try:
                info = zf.getinfo("content.xml")
            except KeyError as exc:
                raise ValueError(".ods archive is missing content.xml") from exc
            if info.file_size > max_xml_bytes:
                raise ValueError(
                    f".ods content.xml declared size exceeds {max_xml_bytes} byte cap"
                )
            with zf.open(info, "r") as fp:
                xml_bytes = fp.read(max_xml_bytes + 1)
            if len(xml_bytes) > max_xml_bytes:
                raise ValueError(
                    f".ods content.xml uncompressed size exceeds {max_xml_bytes} byte cap"
                )
    except zipfile.BadZipFile as exc:
        raise ValueError(f"invalid .ods zip archive: {exc}") from exc

    try:
        root = DefusedET.fromstring(xml_bytes)
    except Exception as exc:
        raise ValueError(f"invalid .ods content.xml: {exc}") from exc

    table_tag = f"{{{_ODF_TABLE_NS}}}table"
    row_tag = f"{{{_ODF_TABLE_NS}}}table-row"
    cell_tag = f"{{{_ODF_TABLE_NS}}}table-cell"
    covered_cell_tag = f"{{{_ODF_TABLE_NS}}}covered-table-cell"
    p_tag = f"{{{_ODF_TEXT_NS}}}p"
    rows_rep_attr = f"{{{_ODF_TABLE_NS}}}number-rows-repeated"
    cols_rep_attr = f"{{{_ODF_TABLE_NS}}}number-columns-repeated"
    formula_attr = f"{{{_ODF_TABLE_NS}}}formula"
    office_value_attr = f"{{{_ODF_OFFICE_NS}}}value"
    office_string_attr = f"{{{_ODF_OFFICE_NS}}}string-value"
    office_type_attr = f"{{{_ODF_OFFICE_NS}}}value-type"

    tables = list(root.iter(table_tag))
    if sheet_index >= len(tables):
        return {
            "cell": cell.upper(),
            "found": False,
            "value": None,
            "display_text": None,
            "office_value": None,
            "value_type": None,
            "formula": None,
        }

    table = tables[sheet_index]
    cur_row = 0
    for row_el in table:
        if row_el.tag != row_tag:
            continue
        row_rep = _parse_repeat_count(row_el.attrib.get(rows_rep_attr))
        if cur_row + row_rep <= target_row:
            cur_row += row_rep
            continue
        if cur_row > target_row:
            break

        cur_col = 0
        for cell_el in row_el:
            if cell_el.tag not in (cell_tag, covered_cell_tag):
                continue
            col_rep = _parse_repeat_count(cell_el.attrib.get(cols_rep_attr))
            if cur_col + col_rep <= target_col:
                cur_col += col_rep
                continue
            if cur_col > target_col:
                break

            paragraphs = ["".join(p.itertext()) for p in cell_el.findall(p_tag)]
            display_text = "\n".join(paragraphs).strip() if paragraphs else ""
            office_val = cell_el.attrib.get(office_value_attr)
            if office_val is None:
                office_val = cell_el.attrib.get(office_string_attr)
            value_type = cell_el.attrib.get(office_type_attr)
            formula = cell_el.attrib.get(formula_attr)

            resolved = display_text if display_text != "" else (
                str(office_val).strip() if office_val is not None else ""
            )
            return {
                "cell": cell.upper(),
                "found": bool(resolved != "" or office_val is not None),
                "value": resolved if resolved != "" else None,
                "display_text": display_text or None,
                "office_value": office_val,
                "value_type": value_type,
                "formula": formula,
            }
        break

    return {
        "cell": cell.upper(),
        "found": False,
        "value": None,
        "display_text": None,
        "office_value": None,
        "value_type": None,
        "formula": None,
    }


def build_minimal_ods_bytes(
    cells: Mapping[str, str | int | float],
    *,
    formulas: Mapping[str, str] | None = None,
    sheet_name: str = "Sheet1",
) -> bytes:
    """Build a minimal valid LibreOffice-compatible ``.ods`` archive in memory.

    Accepts A1 cell coordinates mapped to values (e.g. ``{"A1": 23, "B1": 45, "C1": 68}``)
    and optional formulas (e.g. ``{"C1": "of:=SUM([.A1];[.B1])"}``).
    """
    grid: dict[int, dict[int, tuple[str | int | float, str | None]]] = {}
    max_row = -1
    max_col = -1
    formula_map = {k.upper(): v for k, v in (formulas or {}).items()}
    for ref, val in cells.items():
        r, c = parse_a1_cell_ref(ref)
        max_row = max(max_row, r)
        max_col = max(max_col, c)
        grid.setdefault(r, {})[c] = (val, formula_map.get(ref.upper()))

    row_xml_parts: list[str] = []
    for r in range(max_row + 1):
        row_cells = grid.get(r, {})
        cell_parts: list[str] = []
        for c in range(max_col + 1):
            if c not in row_cells:
                cell_parts.append("<table:table-cell/>")
                continue
            val, formula = row_cells[c]
            formula_attr = f' table:formula="{_xml_escape(formula)}"' if formula else ""
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                num_text = _normalize_numeric_string(str(val))
                cell_parts.append(
                    f'<table:table-cell office:value-type="float" '
                    f'office:value="{_xml_escape(str(val))}"{formula_attr}>'
                    f"<text:p>{_xml_escape(num_text)}</text:p>"
                    "</table:table-cell>"
                )
            else:
                text_val = str(val)
                cell_parts.append(
                    f'<table:table-cell office:value-type="string"{formula_attr}>'
                    f"<text:p>{_xml_escape(text_val)}</text:p>"
                    "</table:table-cell>"
                )
        row_xml_parts.append(f"<table:table-row>{''.join(cell_parts)}</table:table-row>")

    content_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<office:document-content xmlns:office="{_ODF_OFFICE_NS}" '
        f'xmlns:table="{_ODF_TABLE_NS}" xmlns:text="{_ODF_TEXT_NS}" '
        'office:version="1.2">\n'
        "  <office:body>\n"
        "    <office:spreadsheet>\n"
        f'      <table:table table:name="{_xml_escape(sheet_name)}">\n'
        f"        {''.join(row_xml_parts)}\n"
        "      </table:table>\n"
        "    </office:spreadsheet>\n"
        "  </office:body>\n"
        "</office:document-content>\n"
    )
    manifest_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" '
        'manifest:version="1.2">\n'
        '  <manifest:file-entry manifest:full-path="/" '
        'manifest:media-type="application/vnd.oasis.opendocument.spreadsheet"/>\n'
        '  <manifest:file-entry manifest:full-path="content.xml" '
        'manifest:media-type="text/xml"/>\n'
        "</manifest:manifest>\n"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "mimetype",
            "application/vnd.oasis.opendocument.spreadsheet",
            compress_type=zipfile.ZIP_STORED,
        )
        zf.writestr("META-INF/manifest.xml", manifest_xml.encode("utf-8"))
        zf.writestr("content.xml", content_xml.encode("utf-8"))
    return buf.getvalue()


# --- Verifier-side task graders (NEVER self-reported) --------------------------------


def _agent_terminate_observation(desktop_session: Any | None) -> dict[str, Any]:
    if desktop_session is None:
        return {"agent_terminated": None, "agent_terminate_status": None}
    return {
        "agent_terminated": bool(getattr(desktop_session, "terminated", False)),
        "agent_terminate_status": getattr(desktop_session, "terminate_status", None),
    }


def _query_browser_door(
    browser_query: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None,
    desktop_session: Any | None,
) -> dict[str, Any]:
    """Read URL, title, and DOM text through the door's browser query interface."""
    if callable(browser_query):
        raw = browser_query()
        return dict(raw) if isinstance(raw, Mapping) else {}
    if isinstance(browser_query, Mapping):
        return dict(browser_query)
    browser = getattr(desktop_session, "browser", None) if desktop_session is not None else None
    if browser is None:
        return {"url": "", "title": "", "dom_text": ""}
    url = str(browser.current_url() or "") if callable(getattr(browser, "current_url", None)) else ""
    title = str(browser.page_title() or "") if callable(getattr(browser, "page_title", None)) else ""
    dom_text = str(browser.dom_text() or "") if callable(getattr(browser, "dom_text", None)) else ""
    return {"url": url, "title": title, "dom_text": dom_text}


def verify_desktop_firefox_task(
    task: DesktopCuaTask,
    *,
    desktop_session: Any | None = None,
    browser_query: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None = None,
) -> DesktopTaskVerification:
    """Verify ``desktop-firefox-1`` via live browser door title/DOM/URL query (zero egress)."""
    obs_term = _agent_terminate_observation(desktop_session)
    try:
        page = _query_browser_door(browser_query, desktop_session)
    except Exception as exc:  # noqa: BLE001
        decision = Decision(
            status=Status.ERRORED,
            failure_code="evidence_unmeasured",
            failure_detail=f"browser door query failed: {exc}",
        )
        return DesktopTaskVerification(
            task_id=task.task_id,
            verifier_kind=task.verifier_kind,
            passed=False,
            decision=decision,
            reward=reward_for(decision),
            reason=f"browser door query error: {exc}",
            evidence={**obs_term, "error": str(exc)},
        )

    url = str(page.get("url") or "").strip()
    title = str(page.get("title") or "").strip()
    dom_text = str(page.get("dom_text") or "")
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()

    allowed_hosts = {
        str(h).lower()
        for h in task.verifier_config.get(
            "allowlisted_hosts", tuple(EXAMPLE_TEST_ALLOWLISTED_HOSTS)
        )
    }
    expected_title = str(task.verifier_config.get("expected_title") or task.expected_output)
    expected_dom = str(task.verifier_config.get("expected_dom_text") or task.expected_output)

    url_ok = scheme in ("http", "https") and host in allowed_hosts
    title_ok = expected_title in title
    dom_ok = expected_dom in dom_text
    passed = bool(url_ok and (title_ok or dom_ok))

    if passed:
        reason = f"verified local {host} page displays {expected_title!r}"
    elif not url_ok:
        reason = (
            f"browser URL {url!r} is not on allowlisted local fixture hosts "
            f"{sorted(allowed_hosts)}"
        )
    else:
        reason = (
            f"expected {expected_title!r} in page title/DOM on {url!r}, "
            f"got title={title!r}"
        )

    decision = Decision(status=Status.PASSED if passed else Status.FAILED)
    return DesktopTaskVerification(
        task_id=task.task_id,
        verifier_kind=task.verifier_kind,
        passed=passed,
        decision=decision,
        reward=reward_for(decision),
        reason=reason,
        evidence={
            **obs_term,
            "url": url,
            "host": host,
            "url_allowlisted": url_ok,
            "title": title,
            "title_matched": title_ok,
            "dom_matched": dom_ok,
        },
    )


def verify_desktop_terminal_task(
    task: DesktopCuaTask,
    *,
    desktop_session: Any | None = None,
    workspace_dir: Path | str | None = None,
) -> DesktopTaskVerification:
    """Verify ``desktop-terminal-2`` by inspecting the workspace output file."""
    obs_term = _agent_terminate_observation(desktop_session)
    ws = (
        Path(workspace_dir)
        if workspace_dir is not None
        else (
            Path(desktop_session.workspace_dir)
            if desktop_session is not None and getattr(desktop_session, "workspace_dir", None)
            else None
        )
    )
    if ws is None:
        decision = Decision(
            status=Status.ERRORED,
            failure_code="evidence_unmeasured",
            failure_detail="workspace_dir is not available for terminal verification",
        )
        return DesktopTaskVerification(
            task_id=task.task_id,
            verifier_kind=task.verifier_kind,
            passed=False,
            decision=decision,
            reward=reward_for(decision),
            reason="workspace_dir unavailable",
            evidence=obs_term,
        )

    filename = str(task.verifier_config.get("filename") or TERMINAL_OUTPUT_FILENAME)
    expected_sub = str(task.verifier_config.get("expected_substring") or task.expected_output)
    raw, err = _read_workspace_file_bounded(ws, filename, max_bytes=MAX_WORKSPACE_TEXT_BYTES)
    if err is not None or raw is None:
        decision = Decision(status=Status.FAILED)
        return DesktopTaskVerification(
            task_id=task.task_id,
            verifier_kind=task.verifier_kind,
            passed=False,
            decision=decision,
            reward=reward_for(decision),
            reason=err or f"missing {filename}",
            evidence={**obs_term, "filename": filename, "file_present": False},
        )

    text = raw.decode("utf-8", errors="replace")
    passed = expected_sub in text
    decision = Decision(status=Status.PASSED if passed else Status.FAILED)
    reason = (
        f"verified {filename!r} contains {expected_sub!r}"
        if passed
        else f"workspace file {filename!r} did not contain expected output"
    )
    return DesktopTaskVerification(
        task_id=task.task_id,
        verifier_kind=task.verifier_kind,
        passed=passed,
        decision=decision,
        reward=reward_for(decision),
        reason=reason,
        evidence={
            **obs_term,
            "filename": filename,
            "file_present": True,
            "bytes_read": len(raw),
            "matched": passed,
        },
    )


def verify_desktop_calc_task(
    task: DesktopCuaTask,
    *,
    desktop_session: Any | None = None,
    workspace_dir: Path | str | None = None,
) -> DesktopTaskVerification:
    """Verify ``desktop-calc-3`` by parsing cell C1 from the saved ``.ods`` archive."""
    obs_term = _agent_terminate_observation(desktop_session)
    ws = (
        Path(workspace_dir)
        if workspace_dir is not None
        else (
            Path(desktop_session.workspace_dir)
            if desktop_session is not None and getattr(desktop_session, "workspace_dir", None)
            else None
        )
    )
    if ws is None:
        decision = Decision(
            status=Status.ERRORED,
            failure_code="evidence_unmeasured",
            failure_detail="workspace_dir is not available for Calc verification",
        )
        return DesktopTaskVerification(
            task_id=task.task_id,
            verifier_kind=task.verifier_kind,
            passed=False,
            decision=decision,
            reward=reward_for(decision),
            reason="workspace_dir unavailable",
            evidence=obs_term,
        )

    filename = str(task.verifier_config.get("filename") or CALC_OUTPUT_FILENAME)
    cell_ref = str(task.verifier_config.get("cell") or CALC_TARGET_CELL).upper()
    expected_val = _normalize_numeric_string(
        str(task.verifier_config.get("expected_value") or task.expected_output)
    )

    raw_ods, err = _read_workspace_file_bounded(ws, filename, max_bytes=MAX_ODS_ARCHIVE_BYTES)
    if err is not None or raw_ods is None:
        decision = Decision(status=Status.FAILED)
        return DesktopTaskVerification(
            task_id=task.task_id,
            verifier_kind=task.verifier_kind,
            passed=False,
            decision=decision,
            reward=reward_for(decision),
            reason=err or f"missing {filename}",
            evidence={
                **obs_term,
                "filename": filename,
                "cell": cell_ref,
                "file_present": False,
            },
        )

    try:
        parsed_cell = read_ods_cell_value(raw_ods, cell=cell_ref)
    except ValueError as exc:
        decision = Decision(status=Status.FAILED)
        return DesktopTaskVerification(
            task_id=task.task_id,
            verifier_kind=task.verifier_kind,
            passed=False,
            decision=decision,
            reward=reward_for(decision),
            reason=f"could not parse {filename!r}: {exc}",
            evidence={
                **obs_term,
                "filename": filename,
                "cell": cell_ref,
                "file_present": True,
                "parse_error": str(exc),
            },
        )

    candidates: set[str] = set()
    for raw_candidate in (parsed_cell.get("value"), parsed_cell.get("office_value")):
        if raw_candidate is not None and str(raw_candidate).strip():
            candidates.add(_normalize_numeric_string(str(raw_candidate)))

    passed = bool(parsed_cell.get("found")) and expected_val in candidates
    decision = Decision(status=Status.PASSED if passed else Status.FAILED)
    reason = (
        f"verified {filename!r} cell {cell_ref} == {expected_val!r}"
        if passed
        else f"cell {cell_ref} in {filename!r} was {parsed_cell.get('value')!r}, expected {expected_val!r}"
    )
    return DesktopTaskVerification(
        task_id=task.task_id,
        verifier_kind=task.verifier_kind,
        passed=passed,
        decision=decision,
        reward=reward_for(decision),
        reason=reason,
        evidence={
            **obs_term,
            "filename": filename,
            "cell": cell_ref,
            "file_present": True,
            "observed_value": parsed_cell.get("value"),
            "office_value": parsed_cell.get("office_value"),
            "formula": parsed_cell.get("formula"),
            "matched": passed,
        },
    )


def verify_desktop_task(
    task: DesktopCuaTask | str,
    *,
    desktop_session: Any | None = None,
    workspace_dir: Path | str | None = None,
    browser_query: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None = None,
) -> DesktopTaskVerification:
    """Run the verifier-side check for a reference Desktop CUA task.

    SECURITY: Agent ``terminate(status='success')`` NEVER awards reward ``1.0``;
    reward is decided strictly from verifier evidence via ``Decision`` / ``reward_for``.
    """
    resolved = task if isinstance(task, DesktopCuaTask) else get_desktop_cua_task(task)
    if resolved.verifier_kind == "browser_dom_title":
        return verify_desktop_firefox_task(
            resolved,
            desktop_session=desktop_session,
            browser_query=browser_query,
        )
    if resolved.verifier_kind == "workspace_file_contains":
        return verify_desktop_terminal_task(
            resolved,
            desktop_session=desktop_session,
            workspace_dir=workspace_dir,
        )
    if resolved.verifier_kind == "ods_cell_value":
        return verify_desktop_calc_task(
            resolved,
            desktop_session=desktop_session,
            workspace_dir=workspace_dir,
        )
    raise ValueError(f"unsupported desktop verifier_kind: {resolved.verifier_kind!r}")


__all__ = [
    "CALC_OUTPUT_FILENAME",
    "CALC_TARGET_CELL",
    "DESKTOP_CUA_PACK_ID",
    "DESKTOP_CUA_RESOLUTION",
    "DESKTOP_CUA_SPLITS",
    "DESKTOP_CUA_TASKS",
    "EXAMPLE_TEST_ALLOWLISTED_HOSTS",
    "EXAMPLE_TEST_HOST",
    "EXAMPLE_TEST_HTML",
    "EXAMPLE_TEST_URL",
    "TERMINAL_OUTPUT_FILENAME",
    "DesktopCuaTask",
    "DesktopTaskVerification",
    "LocalExampleTestServer",
    "build_minimal_ods_bytes",
    "desktop_cua_splits",
    "get_desktop_cua_task",
    "list_desktop_cua_tasks",
    "parse_a1_cell_ref",
    "read_ods_cell_value",
    "verify_desktop_calc_task",
    "verify_desktop_firefox_task",
    "verify_desktop_task",
    "verify_desktop_terminal_task",
]
