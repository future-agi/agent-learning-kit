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
        return NotebookCell(
            cell_id=str(uuid4()),
            cell_type=cell_type,
            code=code,
            output=self._format_output(result),
            error=result.error,
            execution_count=self._exec_count,
            has_image=len(result.images) > 0,
            images=list(result.images),
            success=bool(result.success),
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
    "OUTPUT_PREVIEW_MAX_CHARS",
    "CellResult",
    "NotebookCell",
    "NotebookTracker",
    "format_cell_result_for_llm",
]
