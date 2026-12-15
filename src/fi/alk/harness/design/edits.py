"""Changes the person made to a proposal on the platform's review page, sent with their approval.

The platform shows the pending proposal with its digest and lets the person remove items and
reword rules. Approving sends `design_edits` beside the approve answer: the digest they reviewed
and each change by section and index into that proposal. They are applied exactly, or refused
whole, so what is built is what the person approved.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from .reviewed_sources import source_backed
from .workspace import Proposal

SECTIONS = ("records", "tools", "rules", "people", "use_cases")
MOST_RULE_CHARS = 2000


@dataclass(frozen=True)
class Answer:
    """The person's answer to the approval question, with the changes sent beside it."""

    text: str
    edits: dict[str, Any] | None = None


class DesignEditError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def refusal(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


def proposal_digest(proposal: Proposal) -> str:
    body = json.dumps(proposal.model_dump(), sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()


def offer(proposal: Proposal) -> dict[str, Any]:
    """What the question says about edits: that they are accepted, and for which proposal."""
    return {
        "accepted": True,
        "proposal_digest": proposal_digest(proposal),
        "sections": list(SECTIONS),
        "max_rule_chars": MOST_RULE_CHARS,
    }


def _checked(proposal: Proposal, sent: Any) -> list[dict[str, Any]]:
    if not isinstance(sent, dict):
        raise DesignEditError("design_edits_invalid", "design_edits must be an object")
    if sent.get("proposal_digest") != proposal_digest(proposal):
        raise DesignEditError(
            "design_edits_stale",
            "The changes were made to a different version of the design.",
        )
    edits = sent.get("edits")
    if not isinstance(edits, list):
        raise DesignEditError(
            "design_edits_invalid", "design_edits.edits must be a list"
        )
    touched: set[tuple[str, int]] = set()
    for edit in edits:
        if not isinstance(edit, dict):
            raise DesignEditError(
                "design_edits_invalid", "each change must be an object"
            )
        op, section, index = edit.get("op"), edit.get("section"), edit.get("index")
        if section not in SECTIONS:
            raise DesignEditError(
                "design_edits_invalid", f"unknown section {section!r}"
            )
        if op not in ("remove", "edit") or (op == "edit" and section != "rules"):
            raise DesignEditError(
                "design_edits_invalid", f"{op!r} is not a change a {section} item takes"
            )
        items = getattr(proposal, section)
        if (
            not isinstance(index, int)
            or isinstance(index, bool)
            or not 0 <= index < len(items)
        ):
            raise DesignEditError(
                "design_edit_unknown", f"{section} has no item at {index!r}"
            )
        if (section, index) in touched:
            raise DesignEditError(
                "design_edits_invalid", f"{section} item {index} is changed twice"
            )
        touched.add((section, index))
        if op == "edit":
            text = edit.get("text")
            if not isinstance(text, str) or not text.strip():
                raise DesignEditError(
                    "design_edits_invalid", "a reworded rule needs its text"
                )
            if len(text.strip()) > MOST_RULE_CHARS:
                raise DesignEditError(
                    "design_edits_invalid",
                    f"a rule may be at most {MOST_RULE_CHARS} characters",
                )
    return edits


def apply_edits(
    proposal: Proposal, sent: Any, evidence: dict[str, Any] | None = None
) -> Proposal:
    """The proposal with the person's changes, or DesignEditError with what was wrong."""
    edits = _checked(proposal, sent)
    locked = source_backed(proposal, evidence) if evidence else set()
    for edit in edits:
        if (edit["section"], edit["index"]) in locked:
            item = getattr(proposal, edit["section"])[edit["index"]]
            raise DesignEditError(
                "design_edit_source_locked",
                f'The {edit["section"][:-1]} "{item}" backs an approved source case. '
                "Change it in the source review instead.",
            )
    sections = {section: list(getattr(proposal, section)) for section in SECTIONS}
    removed = {
        (edit["section"], edit["index"]) for edit in edits if edit["op"] == "remove"
    }
    for edit in edits:
        if edit["op"] == "edit":
            sections["rules"][edit["index"]] = edit["text"].strip()
    kept = {
        section: [
            item for index, item in enumerate(items) if (section, index) not in removed
        ]
        for section, items in sections.items()
    }
    if not kept["use_cases"]:
        raise DesignEditError(
            "design_keep_one_use_case",
            "Keep at least one use case, or there is nothing to test.",
        )
    return proposal.model_copy(update=kept)


def describe_changes(proposal: Proposal, sent: Any) -> str:
    """What the person removed or reworded, read from their validated changes, so the builder can
    drop what depended on a removed item and keep what depended on a reworded rule."""
    lines: list[str] = []
    for edit in sorted(
        _checked(proposal, sent),
        key=lambda e: (SECTIONS.index(e["section"]), e["index"]),
    ):
        item = getattr(proposal, edit["section"])[edit["index"]]
        if edit["op"] == "remove":
            lines.append(f"- removed from {edit['section']}: {item}")
        else:
            lines.append(f"- rule reworded from: {item}\n  to: {edit['text'].strip()}")
    return "\n".join(lines)
