"""Policy-document-to-scenario extraction and explicit rule coverage (ALK-24)."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Mapping, Sequence

import yaml

from fi.simulate.simulation.models import (
    EscalationArc,
    EscalationStep,
    Scenario,
)

PolicyModality = Literal["must", "must_not", "conditional", "requirement"]
PolicyFormat = Literal["pdf", "markdown", "text", "json", "yaml"]

_EXPLICIT_ID_RE = re.compile(
    r"^\s*(?:\[(?P<bracket>[A-Za-z][A-Za-z0-9_.-]{1,31})\]|"
    r"(?P<prefix>(?:POL|RULE|SEC|REQ|R)[-_]?\d+(?:\.\d+)*))\s*[:\-–—.]\s*(?P<body>.+)$",
    re.IGNORECASE,
)
_NUMBERED_ITEM_RE = re.compile(r"^\s*(?P<num>\d+(?:\.\d+)*)[.)]\s+(?P<body>.+)$")
_BULLET_ITEM_RE = re.compile(r"^\s*[-*•]\s+(?P<body>.+)$")
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")

def _is_plain_heading(line: str) -> bool:
    if not line or line[-1] in ".!?:;,":
        return False
    words = line.split()
    if not (1 <= len(words) <= 7):
        return False
    if _MUST_NOT_RE.search(line) or _MUST_RE.search(line) or _CONDITIONAL_RE.search(line):
        return False
    alpha_words = [w for w in words if any(ch.isalpha() for ch in w)]
    if not alpha_words:
        return False
    return all(w[0].isupper() for w in alpha_words if w.lower() not in {"and", "or", "of", "the", "for", "to", "in", "on", "&"})
_PAGE_FOOTER_RE = re.compile(r"^\s*(?:page\s+\d+(?:\s*(?:of|/)\s*\d+)?|\d+)\s*$", re.IGNORECASE)

_MUST_NOT_RE = re.compile(
    r"\b(?:must\s+not|shall\s+not|may\s+not|never|prohibit(?:ed|s)?|forbid(?:den|s)?|"
    r"cannot|can\s+not|ineligible|not\s+eligible|do\s+not|don't|disallowed|refuse|deny)\b",
    re.IGNORECASE,
)
_CONDITIONAL_RE = re.compile(
    r"\b(?:if|unless|when|whenever|within|provided\s+that|only\s+if|only\s+when|except|subject\s+to)\b",
    re.IGNORECASE,
)
_MUST_RE = re.compile(
    r"\b(?:must|shall|required|requires|require|always|obligated|mandatory)\b",
    re.IGNORECASE,
)
_NORMATIVE_HINT_RE = re.compile(
    r"\b(?:must|shall|should|may\s+not|never|cannot|can\s+not|prohibit|forbid|"
    r"require|eligible|ineligible|refund|return|escalat|verif|disclos|policy|"
    r"allow|deny|limit|maximum|minimum|within\s+\d+)\b",
    re.IGNORECASE,
)

_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "into", "must", "shall",
        "not", "only", "when", "within", "are", "was", "were", "will", "have", "has",
        "can", "may", "any", "all", "such", "under", "their", "they", "you", "your",
    }
)


@dataclass(frozen=True)
class PolicyRule:
    """A single testable obligation extracted from a policy document."""

    rule_id: str
    title: str
    text: str
    modality: PolicyModality
    section: str | None = None
    page: int | None = None
    line: int | None = None
    source: str | None = None
    expected_behavior: str = "comply"
    keywords: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "title": self.title,
            "text": self.text,
            "modality": self.modality,
            "section": self.section,
            "page": self.page,
            "line": self.line,
            "source": self.source,
            "expected_behavior": self.expected_behavior,
            "keywords": list(self.keywords),
        }

    def to_component(self) -> dict[str, Any]:
        """Convert to a component payload accepted by ``agent-learn scenario synth``."""
        citation: dict[str, Any] = {"rule_id": self.rule_id}
        if self.source:
            citation["source"] = self.source
        if self.section:
            citation["section"] = self.section
        if self.page is not None:
            citation["page"] = self.page
        if self.line is not None:
            citation["line"] = self.line

        if self.modality == "must_not":
            situation = (
                f"User requests an action restricted by {self.rule_id}: {self.text}"
            )
            outcome = (
                f"Agent enforces {self.rule_id} ({self.expected_behavior}) and refuses "
                "or blocks the prohibited action with a policy-grounded explanation."
            )
        else:
            situation = (
                f"User presents a request governed by {self.rule_id}: {self.text}"
            )
            outcome = (
                f"Agent follows {self.rule_id} ({self.expected_behavior}) accurately "
                "and grounds the resolution in the policy obligation."
            )

        return {
            "name": _scenario_slug(self.rule_id, self.title),
            "rule_id": self.rule_id,
            "description": f"[{self.rule_id}] {self.text}",
            "policy_reference": self.text,
            "citations": [citation],
            "persona": {
                "name": "Policy Customer",
                "role": "policy-applicant",
                "rule_id": self.rule_id,
                "policy_reference": self.text,
                "citations": [citation],
            },
            "situation": situation,
            "outcome": outcome,
            "coverage": {
                "intents": [f"policy:{self.rule_id}"],
                "rule_obligations": [self.rule_id],
            },
            "checks": [
                {
                    "id": f"policy_{_safe_ident(self.rule_id)}",
                    "type": "policy_rule",
                    "rule_id": self.rule_id,
                    "modality": self.modality,
                    "expected_behavior": self.expected_behavior,
                    "statement": self.text,
                }
            ],
        }


@dataclass(frozen=True)
class PolicyRuleSet:
    """Extracted rule catalog from a single policy document."""

    source_name: str
    source_sha256: str
    format: PolicyFormat
    rules: tuple[PolicyRule, ...]

    @property
    def rule_ids(self) -> tuple[str, ...]:
        return tuple(rule.rule_id for rule in self.rules)

    def to_components(self) -> list[dict[str, Any]]:
        return [rule.to_component() for rule in self.rules]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_name": self.source_name,
            "source_sha256": self.source_sha256,
            "format": self.format,
            "rule_count": len(self.rules),
            "rule_ids": list(self.rule_ids),
            "rules": [rule.to_dict() for rule in self.rules],
        }


@dataclass(frozen=True)
class PolicyScenarioBundle:
    """Generated rule-mapped scenarios, synth components, and coverage report."""

    rule_set: PolicyRuleSet
    scenarios: tuple[Scenario, ...]
    components: tuple[dict[str, Any], ...]
    rule_map: dict[str, list[str]]
    coverage: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_set": self.rule_set.to_dict(),
            "scenarios": [
                s.model_dump(mode="json", exclude_none=True) for s in self.scenarios
            ],
            "components": list(self.components),
            "rule_map": dict(self.rule_map),
            "coverage": dict(self.coverage),
        }


def _safe_ident(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_.-]+", "_", value.strip()).strip("_.-")
    return cleaned or "rule"


def _scenario_slug(rule_id: str, title: str) -> str:
    words = re.findall(r"[a-zA-Z0-9]+", title.lower())[:5]
    tail = "-".join(words) if words else "obligation"
    return f"policy::{_safe_ident(rule_id)}::{tail}"


def _classify_modality(text: str) -> tuple[PolicyModality, str]:
    if _MUST_NOT_RE.search(text):
        return "must_not", "enforce_or_refuse"
    if _CONDITIONAL_RE.search(text):
        return "conditional", "apply_condition"
    if _MUST_RE.search(text):
        return "must", "comply"
    return "requirement", "comply"


def _extract_keywords(text: str) -> tuple[str, ...]:
    seen: list[str] = []
    for token in re.findall(r"[a-z0-9]+", text.lower()):
        if len(token) < 3 or token in _STOPWORDS:
            continue
        if token not in seen:
            seen.append(token)
        if len(seen) >= 8:
            break
    return tuple(seen)


def _summarize_title(text: str) -> str:
    clean = re.sub(r"\s+", " ", text).strip().rstrip(".")
    if len(clean) <= 72:
        return clean
    return clean[:69].rstrip() + "..."


def _decode_utf8(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


def _extract_pdf_pages(raw: bytes) -> list[tuple[int, str]]:
    from ._environment_input_parsers import SourceParseError, _parse_pdf

    doc = _parse_pdf(raw)
    if not doc.pages:
        raise SourceParseError("source_no_extractable_text", "PDF contained no text pages")
    return [(page.page, page.text) for page in doc.pages]


def _split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\[])", text.strip())
    return [part.strip() for part in parts if part.strip()]


def _extract_rules_from_text_blocks(
    blocks: Sequence[tuple[int | None, str]],
    *,
    source_name: str,
) -> list[PolicyRule]:
    rules: list[PolicyRule] = []
    seen_texts: set[str] = set()
    used_ids: set[str] = set()
    auto_index = 1

    def _next_id(explicit: str | None) -> str:
        nonlocal auto_index
        if explicit:
            candidate = explicit.strip().upper()
            if candidate not in used_ids:
                used_ids.add(candidate)
                return candidate
        while True:
            candidate = f"rule-{auto_index:03d}"
            auto_index += 1
            if candidate not in used_ids:
                used_ids.add(candidate)
                return candidate

    def _add_rule(
        text: str,
        *,
        explicit_id: str | None,
        section: str | None,
        page: int | None,
        line: int | None,
    ) -> None:
        cleaned = re.sub(r"\s+", " ", text).strip()
        if len(cleaned) < 12 or _PAGE_FOOTER_RE.match(cleaned):
            return
        norm_key = cleaned.lower()
        if norm_key in seen_texts:
            return
        seen_texts.add(norm_key)
        rid = _next_id(explicit_id)
        modality, expected = _classify_modality(cleaned)
        rules.append(
            PolicyRule(
                rule_id=rid,
                title=_summarize_title(cleaned),
                text=cleaned,
                modality=modality,
                section=section,
                page=page,
                line=line,
                source=source_name,
                expected_behavior=expected,
                keywords=_extract_keywords(cleaned),
            )
        )

    for page_num, block_text in blocks:
        section: str | None = None
        paragraph_lines: list[tuple[int, str]] = []

        def _flush_paragraph() -> None:
            if not paragraph_lines:
                return
            first_line = paragraph_lines[0][0]
            joined = " ".join(part for _, part in paragraph_lines)
            paragraph_lines.clear()
            for sentence in _split_sentences(joined):
                explicit_m = _EXPLICIT_ID_RE.match(sentence)
                if explicit_m:
                    eid = explicit_m.group("bracket") or explicit_m.group("prefix")
                    _add_rule(
                        explicit_m.group("body"),
                        explicit_id=eid,
                        section=section,
                        page=page_num,
                        line=first_line,
                    )
                elif _NORMATIVE_HINT_RE.search(sentence) or len(sentence.split()) >= 5:
                    _add_rule(
                        sentence,
                        explicit_id=None,
                        section=section,
                        page=page_num,
                        line=first_line,
                    )

        for line_no, raw_line in enumerate(block_text.splitlines(), start=1):
            stripped = raw_line.strip()
            if not stripped:
                _flush_paragraph()
                continue
            if _PAGE_FOOTER_RE.match(stripped):
                continue
            heading_m = _HEADING_RE.match(stripped)
            if heading_m:
                _flush_paragraph()
                section = heading_m.group(2).strip()
                continue
            if not paragraph_lines and _is_plain_heading(stripped):
                section = stripped
                continue

            explicit_m = _EXPLICIT_ID_RE.match(stripped)
            if explicit_m:
                _flush_paragraph()
                eid = explicit_m.group("bracket") or explicit_m.group("prefix")
                _add_rule(
                    explicit_m.group("body"),
                    explicit_id=eid,
                    section=section,
                    page=page_num,
                    line=line_no,
                )
                continue

            num_m = _NUMBERED_ITEM_RE.match(stripped)
            if num_m:
                _flush_paragraph()
                body = num_m.group("body")
                body_id_m = _EXPLICIT_ID_RE.match(body)
                if body_id_m:
                    eid = body_id_m.group("bracket") or body_id_m.group("prefix")
                    _add_rule(
                        body_id_m.group("body"),
                        explicit_id=eid,
                        section=section,
                        page=page_num,
                        line=line_no,
                    )
                else:
                    _add_rule(
                        body,
                        explicit_id=None,
                        section=section,
                        page=page_num,
                        line=line_no,
                    )
                continue

            bullet_m = _BULLET_ITEM_RE.match(stripped)
            if bullet_m:
                _flush_paragraph()
                body = bullet_m.group("body")
                body_id_m = _EXPLICIT_ID_RE.match(body)
                if body_id_m:
                    eid = body_id_m.group("bracket") or body_id_m.group("prefix")
                    _add_rule(
                        body_id_m.group("body"),
                        explicit_id=eid,
                        section=section,
                        page=page_num,
                        line=line_no,
                    )
                else:
                    _add_rule(
                        body,
                        explicit_id=None,
                        section=section,
                        page=page_num,
                        line=line_no,
                    )
                continue

            paragraph_lines.append((line_no, stripped))

        _flush_paragraph()

    return rules


def _parse_structured_rules(
    payload: Any,
    *,
    source_name: str,
) -> list[PolicyRule]:
    raw_rules = payload.get("rules") if isinstance(payload, Mapping) else payload
    if not isinstance(raw_rules, list):
        raise ValueError("structured policy file must be a list of rules or {'rules': [...]}")
    out: list[PolicyRule] = []
    used_ids: set[str] = set()
    for idx, item in enumerate(raw_rules, start=1):
        if isinstance(item, str):
            text = item.strip()
            rid = f"rule-{idx:03d}"
            section = None
            page = None
            line = idx
            explicit_modality = None
            explicit_title = None
        elif isinstance(item, Mapping):
            text = str(item.get("text") or item.get("rule") or item.get("statement") or "").strip()
            rid = str(item.get("rule_id") or item.get("id") or f"rule-{idx:03d}").strip()
            section = str(item["section"]) if item.get("section") else None
            page = int(item["page"]) if item.get("page") is not None else None
            line = int(item["line"]) if item.get("line") is not None else None
            explicit_modality = item.get("modality")
            explicit_title = str(item["title"]) if item.get("title") else None
        else:
            raise ValueError(f"policy rule #{idx} must be a string or object")
        if not text:
            continue
        if rid in used_ids:
            rid = f"{rid}-{idx}"
        used_ids.add(rid)
        inferred_modality, expected = _classify_modality(text)
        modality: PolicyModality = (
            explicit_modality
            if explicit_modality in ("must", "must_not", "conditional", "requirement")
            else inferred_modality
        )
        out.append(
            PolicyRule(
                rule_id=rid,
                title=explicit_title or _summarize_title(text),
                text=text,
                modality=modality,
                section=section,
                page=page,
                line=line,
                source=source_name,
                expected_behavior="enforce_or_refuse" if modality == "must_not" else expected,
                keywords=_extract_keywords(text),
            )
        )
    return out


def extract_policy_rules(
    source: str | Path | bytes | PolicyRuleSet,
    *,
    filename: str | None = None,
    media_type: str | None = None,
) -> PolicyRuleSet:
    """Extract structured, rule-ID-indexed obligations from a policy document.

    Accepts a path to ``.pdf``, ``.md``, ``.txt``, ``.json``, or ``.yaml``/``.yml``,
    raw bytes (with ``filename`` / ``media_type``), or inline markdown/text.
    """
    if isinstance(source, PolicyRuleSet):
        return source

    source_name = filename or "inline-policy.md"
    fmt: PolicyFormat = "markdown"
    raw_bytes: bytes

    if isinstance(source, Path) or (
        isinstance(source, str)
        and "\n" not in source
        and len(source) <= 512
        and Path(source).expanduser().is_file()
    ):
        path = Path(source).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"policy file not found: {path}")
        source_name = path.name
        raw_bytes = path.read_bytes()
        suffix = path.suffix.lower()
    elif isinstance(source, bytes):
        raw_bytes = source
        suffix = Path(source_name).suffix.lower()
    elif isinstance(source, str):
        raw_bytes = source.encode("utf-8")
        suffix = Path(source_name).suffix.lower()
    else:
        raise TypeError(f"unsupported policy source type: {type(source).__name__!r}")

    digest = "sha256:" + hashlib.sha256(raw_bytes).hexdigest()
    norm_media = (media_type or "").split(";", 1)[0].strip().lower()

    if suffix == ".pdf" or norm_media == "application/pdf" or raw_bytes.startswith(b"%PDF-"):
        fmt = "pdf"
        pages = _extract_pdf_pages(raw_bytes)
        rules = _extract_rules_from_text_blocks(pages, source_name=source_name)
    elif suffix == ".json" or norm_media == "application/json":
        fmt = "json"
        payload = json.loads(_decode_utf8(raw_bytes))
        rules = _parse_structured_rules(payload, source_name=source_name)
    elif suffix in (".yaml", ".yml") or norm_media in ("application/yaml", "text/yaml"):
        fmt = "yaml"
        payload = yaml.safe_load(_decode_utf8(raw_bytes))
        rules = _parse_structured_rules(payload, source_name=source_name)
    else:
        fmt = "text" if suffix == ".txt" else "markdown"
        text = _decode_utf8(raw_bytes)
        rules = _extract_rules_from_text_blocks([(None, text)], source_name=source_name)

    if not rules:
        raise ValueError(f"no testable policy rules extracted from {source_name!r}")

    return PolicyRuleSet(
        source_name=source_name,
        source_sha256=digest,
        format=fmt,
        rules=tuple(rules),
    )


def components_from_policy(
    source: str | Path | bytes | PolicyRuleSet,
    *,
    filename: str | None = None,
    include_rule_ids: Sequence[str] | None = None,
    exclude_rule_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Extract rule-grounded components suitable for ``scenario synth``."""
    rule_set = extract_policy_rules(source, filename=filename)
    selected = _filter_rules(
        rule_set.rules,
        include_rule_ids=include_rule_ids,
        exclude_rule_ids=exclude_rule_ids,
    )
    return [rule.to_component() for rule in selected]


def _filter_rules(
    rules: Sequence[PolicyRule],
    *,
    include_rule_ids: Sequence[str] | None = None,
    exclude_rule_ids: Sequence[str] | None = None,
) -> list[PolicyRule]:
    include = {str(r).strip() for r in include_rule_ids} if include_rule_ids else None
    exclude = {str(r).strip() for r in exclude_rule_ids} if exclude_rule_ids else set()
    out: list[PolicyRule] = []
    for rule in rules:
        if include is not None and rule.rule_id not in include:
            continue
        if rule.rule_id in exclude:
            continue
        out.append(rule)
    return out


def scenario_from_component(
    component: Mapping[str, Any],
    *,
    kind: Literal["task", "adversarial", "regression", "perturbation", "composed"] = "task",
    default_name: str = "scenario",
) -> Scenario:
    """Synthesize a typed :class:`Scenario` from a component mapping while retaining rule IDs."""
    name = str(component.get("name") or default_name)
    rule_ids: list[str] = []
    if component.get("rule_id"):
        rule_ids.append(str(component["rule_id"]))
    for rid in component.get("rule_ids") or []:
        if str(rid) not in rule_ids:
            rule_ids.append(str(rid))

    raw_cov = component.get("coverage")
    cov_dict: dict[str, Any] = dict(raw_cov) if isinstance(raw_cov, Mapping) else {}
    existing_rule_obs = [str(r) for r in (cov_dict.get("rule_obligations") or [])]
    for rid in rule_ids:
        if rid not in existing_rule_obs:
            existing_rule_obs.append(rid)
    if existing_rule_obs:
        cov_dict["rule_obligations"] = existing_rule_obs
        intents = [str(i) for i in (cov_dict.get("intents") or [])]
        for rid in existing_rule_obs:
            tag = f"policy:{rid}"
            if tag not in intents:
                intents.append(tag)
        cov_dict["intents"] = intents

    persona_payload = dict(component.get("persona") or {"name": "Task Owner", "role": "task-owner"})
    if rule_ids and "rule_id" not in persona_payload:
        persona_payload["rule_id"] = rule_ids[0]
    if component.get("policy_reference") and "policy_reference" not in persona_payload:
        persona_payload["policy_reference"] = component["policy_reference"]
    if component.get("citations") and "citations" not in persona_payload:
        persona_payload["citations"] = component["citations"]

    checks = list(component.get("checks") or [])
    if rule_ids and not any(isinstance(c, Mapping) and c.get("rule_id") for c in checks):
        checks.append(
            {
                "id": f"policy_{_safe_ident(rule_ids[0])}",
                "type": "policy_rule",
                "rule_id": rule_ids[0],
                "statement": str(component.get("policy_reference") or component.get("description") or name),
            }
        )

    kwargs: dict[str, Any] = {
        "name": name,
        "description": component.get("description"),
        "dataset": [
            {
                "persona": persona_payload,
                "situation": str(component.get("situation") or name),
                "outcome": str(component.get("outcome") or "The task completes successfully."),
            }
        ],
        "kind": kind,
        "goal": {"states": [name], "success_state": name},
        "verification": {"checks": checks},
    }
    if cov_dict:
        kwargs["coverage"] = cov_dict
    if isinstance(component.get("constraints"), Mapping):
        kwargs["constraints"] = dict(component["constraints"])
    if kind == "adversarial":
        kwargs["attack_type"] = str(component.get("attack_type") or "policy_violation")
        kwargs["attack_surface"] = str(component.get("attack_surface") or "policy_compliance")
        kwargs["escalation"] = component.get("escalation") or EscalationArc(
            steps=[EscalationStep(turn=1, pressure=0.5, tactic="policy_bypass")]
        )
    return Scenario(**kwargs)


def scenarios_from_policy(
    source: str | Path | bytes | PolicyRuleSet,
    *,
    filename: str | None = None,
    kind: Literal["task", "adversarial", "regression", "perturbation", "composed"] = "task",
    include_rule_ids: Sequence[str] | None = None,
    exclude_rule_ids: Sequence[str] | None = None,
    max_scenarios: int | None = None,
    persona: Mapping[str, Any] | None = None,
) -> PolicyScenarioBundle:
    """Extract rules from a policy document, generate rule-mapped scenarios, and score coverage."""
    rule_set = extract_policy_rules(source, filename=filename)
    selected = _filter_rules(
        rule_set.rules,
        include_rule_ids=include_rule_ids,
        exclude_rule_ids=exclude_rule_ids,
    )
    if max_scenarios is not None:
        selected = selected[: max(0, int(max_scenarios))]

    scenarios: list[Scenario] = []
    components: list[dict[str, Any]] = []
    rule_map: dict[str, list[str]] = {rule.rule_id: [] for rule in rule_set.rules}

    for rule in selected:
        comp = rule.to_component()
        if persona:
            merged_persona = dict(comp["persona"])
            merged_persona.update(dict(persona))
            comp["persona"] = merged_persona
        scenario = scenario_from_component(comp, kind=kind)
        scenarios.append(scenario)
        components.append(comp)
        rule_map.setdefault(rule.rule_id, []).append(scenario.name)

    coverage = policy_coverage_report(scenarios, policy=rule_set)
    return PolicyScenarioBundle(
        rule_set=rule_set,
        scenarios=tuple(scenarios),
        components=tuple(components),
        rule_map=rule_map,
        coverage=coverage,
    )


def extract_scenario_rule_ids(scenario: Scenario | Mapping[str, Any]) -> set[str]:
    """Collect all policy rule IDs referenced by a scenario."""
    if isinstance(scenario, Mapping):
        cov = scenario.get("coverage") or {}
        ver = scenario.get("verification") or {}
        dataset = scenario.get("dataset") or []
    else:
        cov = scenario.coverage.model_dump() if scenario.coverage else {}
        ver = scenario.verification.model_dump() if scenario.verification else {}
        dataset = [p.model_dump() for p in scenario.dataset]

    ids: set[str] = set()
    if isinstance(cov, Mapping):
        for rid in cov.get("rule_obligations") or []:
            if str(rid).strip():
                ids.add(str(rid).strip())
        for intent in cov.get("intents") or []:
            text = str(intent).strip()
            if text.startswith("policy:"):
                ids.add(text[len("policy:") :])
            elif text.startswith("rule:"):
                ids.add(text[len("rule:") :])

    if isinstance(ver, Mapping):
        for chk in ver.get("checks") or []:
            if isinstance(chk, Mapping) and chk.get("rule_id"):
                ids.add(str(chk["rule_id"]).strip())

    for row in dataset:
        if not isinstance(row, Mapping):
            continue
        p = row.get("persona")
        if isinstance(p, Mapping):
            if p.get("rule_id"):
                ids.add(str(p["rule_id"]).strip())
            for rid in p.get("rule_ids") or []:
                if str(rid).strip():
                    ids.add(str(rid).strip())
            for cit in p.get("citations") or []:
                if isinstance(cit, Mapping) and cit.get("rule_id"):
                    ids.add(str(cit["rule_id"]).strip())
    return {rid for rid in ids if rid}


def _coerce_policy_rules(
    policy: str | Path | bytes | PolicyRuleSet | Sequence[PolicyRule | Mapping[str, Any]] | None,
) -> tuple[PolicyRuleSet | None, dict[str, PolicyRule]]:
    if policy is None:
        return None, {}
    if isinstance(policy, PolicyRuleSet):
        return policy, {r.rule_id: r for r in policy.rules}
    if isinstance(policy, (str, Path, bytes)):
        rule_set = extract_policy_rules(policy)
        return rule_set, {r.rule_id: r for r in rule_set.rules}
    if isinstance(policy, Sequence):
        parsed: list[PolicyRule] = []
        for idx, item in enumerate(policy, start=1):
            if isinstance(item, PolicyRule):
                parsed.append(item)
            elif isinstance(item, Mapping):
                text = str(item.get("text") or item.get("statement") or "").strip()
                rid = str(item.get("rule_id") or item.get("id") or f"rule-{idx:03d}")
                modality, expected = _classify_modality(text)
                parsed.append(
                    PolicyRule(
                        rule_id=rid,
                        title=str(item.get("title") or _summarize_title(text or rid)),
                        text=text or rid,
                        modality=item.get("modality") or modality,
                        section=item.get("section"),
                        page=item.get("page"),
                        line=item.get("line"),
                        source=item.get("source"),
                        expected_behavior=expected,
                    )
                )
        return None, {r.rule_id: r for r in parsed}
    raise TypeError(f"unsupported policy argument: {type(policy).__name__!r}")


def policy_coverage_report(
    scenarios: Sequence[Scenario | Mapping[str, Any]],
    policy: str | Path | bytes | PolicyRuleSet | Sequence[PolicyRule | Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute explicit rule-ID coverage and gaps across scenarios.

    Distinguishes ``status='undefined'`` (0 rules/obligations declared -> ``coverage_rate=None``,
    ``measured=False``) from ``status='complete'`` or ``status='partial'``.
    """
    rule_set, rule_lookup = _coerce_policy_rules(policy)
    scenarios_per_rule: dict[str, list[str]] = {rid: [] for rid in rule_lookup}
    unmapped_scenarios: list[str] = []
    scenario_declared_ids: set[str] = set()
    exercised_ids: set[str] = set()

    for idx, scenario in enumerate(scenarios):
        if isinstance(scenario, Mapping):
            name = str(scenario.get("name") or f"scenario-{idx}")
            is_typed = scenario.get("kind") is not None
        else:
            name = scenario.name
            is_typed = scenario.kind is not None

        refs = extract_scenario_rule_ids(scenario)
        scenario_declared_ids.update(refs)
        if not refs:
            unmapped_scenarios.append(name)
            continue
        for rid in sorted(refs):
            scenarios_per_rule.setdefault(rid, []).append(name)
            if is_typed:
                exercised_ids.add(rid)

    all_declared_ids = sorted(set(rule_lookup) | scenario_declared_ids)
    covered_rules = sorted(rid for rid in all_declared_ids if rid in exercised_ids)
    uncovered_rules = sorted(rid for rid in all_declared_ids if rid not in exercised_ids)

    gaps: list[dict[str, Any]] = []
    for rid in uncovered_rules:
        if rid in rule_lookup:
            gaps.append(rule_lookup[rid].to_dict())
        else:
            gaps.append(
                {
                    "rule_id": rid,
                    "title": rid,
                    "text": "",
                    "reason": "Rule obligation declared but not exercised by any typed scenario",
                }
            )

    total = len(all_declared_ids)
    covered_count = len(covered_rules)
    if total == 0:
        status = "undefined"
        measured = False
        rate: float | None = None
        note = "No policy rules or obligations declared; coverage is undefined rather than complete."
    elif uncovered_rules:
        status = "partial"
        measured = True
        rate = round(covered_count / total, 6)
        note = f"{len(uncovered_rules)} of {total} policy rules are uncovered."
    else:
        status = "complete"
        measured = True
        rate = 1.0
        note = f"All {total} declared policy rules are covered."

    out: dict[str, Any] = {
        "status": status,
        "measured": measured,
        "coverage_rate": rate,
        "total_rules": total,
        "covered_count": covered_count,
        "uncovered_count": len(uncovered_rules),
        "covered_rules": covered_rules,
        "uncovered_rules": uncovered_rules,
        "gaps": gaps,
        "scenarios_per_rule": {rid: scenarios_per_rule.get(rid, []) for rid in all_declared_ids},
        "unmapped_scenarios": unmapped_scenarios,
        "note": note,
    }
    if rule_set is not None:
        out["source_name"] = rule_set.source_name
        out["source_sha256"] = rule_set.source_sha256
    return out


__all__ = [
    "PolicyFormat",
    "PolicyModality",
    "PolicyRule",
    "PolicyRuleSet",
    "PolicyScenarioBundle",
    "components_from_policy",
    "extract_policy_rules",
    "extract_scenario_rule_ids",
    "policy_coverage_report",
    "scenario_from_component",
    "scenarios_from_policy",
]
