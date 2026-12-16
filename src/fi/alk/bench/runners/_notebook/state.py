"""Notebook state tracker and cell models for ``NotebookCellsRunner``.

Faithful single-copy port of FineEnvs ``00-environments-101/envs/jupyter/core/notebook_tracker.py``
(Apache-2.0) and its normalized ``CellResult`` / ``NotebookCell`` records.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

CODE_PREVIEW_MAX_CHARS = 120
OUTPUT_PREVIEW_MAX_CHARS = 300
MAX_CELL_IMAGES = 8
MAX_IMAGE_BASE64_BYTES = 2 * 1024 * 1024  # 2 MiB per base64 image
MAX_CELL_TEXT_BYTES = 64 * 1024  # 64 KiB UTF-8 bytes
MAX_CELL_ERROR_BYTES = 16 * 1024  # 16 KiB UTF-8 bytes


def truncate_utf8_bytes(text: str, max_bytes: int, label: str = "output") -> str:
    """Truncate ``text`` strictly by UTF-8 byte length with an explicit marker."""
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text
    clipped = raw[:max_bytes].decode("utf-8", errors="ignore")
    return f"{clipped}\n... [truncated {label} at {max_bytes} bytes]"


def bound_cell_result(
    result: CellResult,
    *,
    max_text_bytes: int = MAX_CELL_TEXT_BYTES,
    max_error_bytes: int = MAX_CELL_ERROR_BYTES,
    max_images: int = MAX_CELL_IMAGES,
    max_image_bytes: int = MAX_IMAGE_BASE64_BYTES,
) -> CellResult:
    """Return a copy of ``result`` with bounded text, error, and image payloads."""
    stdout = truncate_utf8_bytes(str(result.stdout or ""), max_text_bytes, "stdout")
    stderr = truncate_utf8_bytes(str(result.stderr or ""), max_text_bytes, "stderr")
    error = (
        truncate_utf8_bytes(str(result.error), max_error_bytes, "error")
        if result.error is not None
        else None
    )

    bounded_text_results: list[str] = []
    remaining_text = max_text_bytes
    text_truncated = False
    for item in result.text_results:
        s = str(item)
        if remaining_text <= 0:
            text_truncated = True
            break
        raw = s.encode("utf-8", errors="replace")
        if len(raw) <= remaining_text:
            bounded_text_results.append(s)
            remaining_text -= len(raw)
        else:
            bounded_text_results.append(
                truncate_utf8_bytes(s, remaining_text, "text_results")
            )
            remaining_text = 0
            text_truncated = True
            break
    if text_truncated and (
        not bounded_text_results
        or "[truncated text_results" not in bounded_text_results[-1]
    ):
        bounded_text_results.append(
            f"... [truncated text_results at {max_text_bytes} bytes]"
        )

    bounded_images: list[str] = []
    dropped_oversized = 0
    dropped_count = 0
    for img in result.images:
        if not isinstance(img, str) or not img:
            continue
        if len(img.encode("utf-8", errors="replace")) > max_image_bytes:
            dropped_oversized += 1
            continue
        if len(bounded_images) >= max_images:
            dropped_count += 1
            continue
        bounded_images.append(img)
    if dropped_oversized or dropped_count:
        parts: list[str] = []
        if dropped_oversized:
            parts.append(
                f"{dropped_oversized} image(s) exceeded {max_image_bytes} bytes"
            )
        if dropped_count:
            parts.append(
                f"{dropped_count} image(s) exceeded max {max_images} per cell"
            )
        bounded_text_results.append(
            f"[truncated images: {'; '.join(parts)}]"
        )

    return CellResult(
        stdout=stdout,
        stderr=stderr,
        error=error,
        error_name=result.error_name,
        text_results=bounded_text_results,
        images=bounded_images,
        execution_count=result.execution_count,
        success=result.success,
    )


@dataclass
class CellResult:
    """Normalized result from a code or shell execution inside a notebook episode."""

    stdout: str = ""
    stderr: str = ""
    error: str | None = None
    error_name: str | None = None
    text_results: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    execution_count: int = 0
    success: bool = True


@dataclass
class NotebookCell:
    """Represents a single executed cell in the notebook history."""

    cell_id: str
    cell_type: str  # "code" | "shell"
    code: str
    output: str
    error: str | None
    execution_count: int
    has_image: bool
    images: list[str]
    success: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "cell_id": self.cell_id,
            "cell_type": self.cell_type,
            "code": self.code,
            "output": self.output,
            "error": self.error,
            "execution_count": self.execution_count,
            "has_image": self.has_image,
            "images": list(self.images),
            "success": self.success,
        }


def format_cell_result_for_llm(result: CellResult) -> str:
    """Format a :class:`CellResult` as a concise string for the LLM."""
    parts: list[str] = []
    if result.stdout:
        parts.append(result.stdout.strip())
    if result.text_results:
        parts.extend(result.text_results)
    if result.images:
        parts.append(f"[Image output: {len(result.images)} image(s) generated]")
    if result.stderr and result.stderr.strip():
        stderr_clean = result.stderr.strip()
        if not result.error or stderr_clean not in result.error:
            parts.append(stderr_clean)
    if result.error:
        parts.append(f"ERROR:\n{result.error}")
    return "\n".join(parts) if parts else "(no output)"


class NotebookTracker:
    """In-memory cell history for one notebook episode.

    Cells are appended on every ``add_*_cell`` call. ``update_last_code_cell``
    replaces the most recent cell and reuses its execution count, implementing
    the edit-and-re-execute pattern used by agents to fix errors without
    cluttering the notebook with failed attempts.
    """

    def __init__(self) -> None:
        self.cells: list[NotebookCell] = []
        self._exec_count: int = 0

    @property
    def execution_count(self) -> int:
        return self._exec_count

    def add_code_cell(self, code: str, result: CellResult) -> NotebookCell:
        """Append a new code cell with its execution result."""
        self._exec_count += 1
        cell = self._make_cell("code", code, result)
        self.cells.append(cell)
        return cell

    def update_last_code_cell(self, code: str, result: CellResult) -> NotebookCell:
        """Replace the last cell with a new code + result pair, reusing its execution count."""
        if self.cells:
            self.cells.pop()
            self._exec_count = max(0, self._exec_count - 1)
        return self.add_code_cell(code, result)

    def add_shell_cell(self, command: str, result: CellResult) -> NotebookCell:
        """Append a shell command cell with code stored as ``$ {command}``."""
        self._exec_count += 1
        cell = self._make_cell("shell", f"$ {command}", result)
        self.cells.append(cell)
        return cell

    def reset(self) -> None:
        """Clear all cells and reset execution counter."""
        self.cells = []
        self._exec_count = 0

    def get_state_summary(
        self, max_cells: int = 10, include_images: bool = False
    ) -> str:
        """Return a compact human-readable summary of recent cells for LLM context.

        Code previews are truncated to 120 characters with newlines rendered as
        `` ↵ ``; outputs and errors are truncated to 300 characters.
        """
        if not self.cells:
            return "No cells executed yet."
        lines: list[str] = []
        recent = self.cells[-max_cells:] if max_cells > 0 else []
        for cell in recent:
            ec = cell.execution_count
            code_preview = cell.code[:CODE_PREVIEW_MAX_CHARS].replace("\n", " ↵ ")
            lines.append(f"[Cell {ec}] {code_preview}")
            if cell.output:
                lines.append(f"  → {cell.output[:OUTPUT_PREVIEW_MAX_CHARS]}")
            if cell.error:
                lines.append(f"  ✗ {cell.error[:OUTPUT_PREVIEW_MAX_CHARS]}")
            if cell.images:
                n = len(cell.images)
                lines.append(f"  🖼 {n} image(s) generated")
                if include_images:
                    for i, b64 in enumerate(cell.images):
                        lines.append(f"  [image {i + 1}] data:image/png;base64,{b64}")
        return "\n".join(lines)

    def _make_cell(
        self, cell_type: str, code: str, result: CellResult
    ) -> NotebookCell:
        bounded = bound_cell_result(result)
        return NotebookCell(
            cell_id=str(uuid4()),
            cell_type=cell_type,
            code=code,
            output=self._format_output(bounded),
            error=bounded.error,
            execution_count=self._exec_count,
            has_image=len(bounded.images) > 0,
            images=list(bounded.images),
            success=bool(bounded.success),
        )

    @staticmethod
    def _format_output(result: CellResult) -> str:
        parts: list[str] = []
        if result.stdout:
            parts.append(result.stdout.strip())
        if result.text_results:
            parts.extend(result.text_results)
        if result.images:
            parts.append(f"[{len(result.images)} image(s) generated]")
        return "\n".join(parts)


__all__ = [
    "CODE_PREVIEW_MAX_CHARS",
    "MAX_CELL_ERROR_BYTES",
    "MAX_CELL_IMAGES",
    "MAX_CELL_TEXT_BYTES",
    "MAX_IMAGE_BASE64_BYTES",
    "OUTPUT_PREVIEW_MAX_CHARS",
    "CellResult",
    "NotebookCell",
    "NotebookTracker",
    "bound_cell_result",
    "format_cell_result_for_llm",
    "truncate_utf8_bytes",
]
