from __future__ import annotations

import ast
import base64
import binascii
import hashlib
import html
import json
import os
import re
import shutil
import tempfile
import urllib.parse
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Final, Literal, TypedDict

from pydantic import JsonValue

from fi.alk.extensions.contracts import Task
from fi.alk.harness.checks import reference_of
from fi.alk.harness.folder import read_folder
from fi.alk.harness.leaks import TextIndex, _contains, _strings, _tokens, normalise
from fi.alk.harness.releases import (
    POLICY,
    SCENARIOS,
    SPLITS,
    SUB_GOALS,
    SUITE_MANIFEST,
    TOOLS,
    WORLD,
    PolicyProfile,
    ReleaseError,
    ScenarioOrigin,
    SuiteReleaseV1,
    SuiteScenario,
    attached_tool_names,
    graded_rules,
    is_site_release,
    load_environment_release,
    load_suite_release,
    load_tools,
    seal_suite_release,
)
from fi.alk.harness.simulator import SIMULATOR
from fi.alk.harness.suite_splits import dump_splits, read_splits
from fi.alk.harness.world.snapshot import restore
from fi.alk.splits import TRAIN
from fi.alk.splits import category as split_category

from .files import (
    SKIPPED_DIR_NAMES,
    SKIPPED_FILE_NAMES,
    SKIPPED_FILE_SUFFIXES,
    _is_appledouble,
)
from .manifest import AnswerExposure, EnvModality

__all__ = [
    "CATALOG_PREVIEW_FIELDS",
    "CATALOG_WITHHELD_FIELDS",
    "ENV_PREVIEW_FIELDS",
    "MAX_INSTRUCTION_CHARS",
    "MAX_PREVIEW_BYTES",
    "MAX_PREVIEW_TASKS",
    "MIN_LEAK_ANSWER_LENGTH",
    "TASK_CARD_FIELDS",
    "WITHHELD_SUMMARY_FIELDS",
    "AnswerExposure",
    "CatalogPreview",
    "CatalogWithheld",
    "EnvPreview",
    "ExtractedTrainSuite",
    "LeakHit",
    "LeakKind",
    "LeakScanResult",
    "PreviewLeakError",
    "PreviewValidationError",
    "PublicSuiteError",
    "PublicSuiteLeakError",
    "PublicSuiteResult",
    "TaskCard",
    "ViewsError",
    "WithheldKind",
    "WithheldSummary",
    "build_preview",
    "build_python_wheel_preview",
    "build_release_pair_preview",
    "build_withheld_summary",
    "extract_train_only_suite",
    "public_suite",
    "scan_directory_for_leaks",
    "scan_texts_for_leaks",
    "to_catalog_preview",
    "validate_preview",
]

MAX_PREVIEW_TASKS: Final[int] = 100
MAX_PREVIEW_BYTES: Final[int] = 256 * 1024
MAX_INSTRUCTION_CHARS: Final[int] = 8_000
MIN_LEAK_ANSWER_LENGTH: Final[int] = 12

TASK_CARD_FIELDS: Final[frozenset[str]] = frozenset(
    {"id", "title", "split", "instruction", "category", "modalities", "tools"}
)
WITHHELD_SUMMARY_FIELDS: Final[frozenset[str]] = frozenset(
    {"test_tasks", "kinds", "answer_exposure"}
)
CATALOG_WITHHELD_FIELDS: Final[frozenset[str]] = frozenset({"test_tasks", "kinds"})
CATALOG_PREVIEW_FIELDS: Final[frozenset[str]] = frozenset({"tasks"})
ENV_PREVIEW_FIELDS: Final[frozenset[str]] = frozenset({"tasks", "withheld"})

_ACTORS_FILENAME: Final[str] = "actors.json"
_POLICY_PROFILE_FILENAME: Final[str] = "policy_profile.json"
_SHORT_KEY_BOUNDARY_LEN: Final[int] = 6
_MIN_HEX_NEEDLE_LEN: Final[int] = 4
_MAX_NESTED_JSON_DEPTH: Final[int] = 4
_SHA256_HEX_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}\Z", re.ASCII)
_BASE64_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"[A-Za-z0-9+/_-]{8,65536}={0,2}", re.ASCII
)


class WithheldKind(str, Enum):
    HELD_OUT_TASKS = "held-out tasks"
    VERIFIER_CODE = "verifier code"
    REFERENCE_SOLUTIONS = "reference solutions"


class LeakKind(str, Enum):
    HELD_OUT_KEY = "held_out_key"
    HELD_OUT_ANSWER = "held_out_answer"


class TaskCard(TypedDict):
    id: str
    title: str
    split: Literal["train"]
    instruction: str
    category: str
    modalities: list[str]
    tools: list[str]


class WithheldSummary(TypedDict):
    test_tasks: int
    kinds: list[str]
    answer_exposure: Literal["withheld", "public_upstream"]


class EnvPreview(TypedDict):
    tasks: list[TaskCard]
    withheld: WithheldSummary


class CatalogPreview(TypedDict):
    tasks: list[TaskCard]


class CatalogWithheld(TypedDict):
    test_tasks: int
    kinds: list[str]


@dataclass(frozen=True)
class LeakHit:
    location: str
    kind: LeakKind
    encoding: str
    needle_sha256: str


@dataclass(frozen=True)
class LeakScanResult:
    hits: tuple[LeakHit, ...]
    checked_keys: int
    checked_answers: int
    not_checked_answers: int


@dataclass(frozen=True)
class ExtractedTrainSuite:
    train_keys: tuple[str, ...]
    held_out_keys: tuple[str, ...]
    all_held_out_keys: tuple[str, ...]
    all_held_out_answers: tuple[str, ...]
    kept_sub_goals: tuple[str, ...]
    dropped_sub_goals: tuple[str, ...]
    narrowed_policy_profile: PolicyProfile | None
    train_entries: tuple[SuiteScenario, ...]
    held_out_entries: tuple[SuiteScenario, ...]
    not_checked_answers: int = 0


@dataclass(frozen=True)
class PublicSuiteResult:
    release: SuiteReleaseV1
    destination: Path
    source_suite_digest: str
    train_keys: tuple[str, ...]
    held_out_keys: tuple[str, ...]
    kept_sub_goals: tuple[str, ...]
    dropped_sub_goals: tuple[str, ...]
    not_checked_answers: int = 0

    @property
    def digest(self) -> str:
        return self.release.digest


class ViewsError(ValueError):
    """Base error raised when building a public suite or preview fails closed."""


class PublicSuiteError(ViewsError):
    """Raised when inputs cannot produce a valid train-only public suite."""


class PublicSuiteLeakError(PublicSuiteError):
    """Raised when held-out keys or answers appear in a staged public suite."""

    def __init__(self, hits: Sequence[LeakHit]) -> None:
        self.hits = tuple(hits)
        locations = sorted({hit.location for hit in self.hits})
        kinds = sorted({hit.kind.value for hit in self.hits})
        super().__init__(
            f"Public suite seal stopped: {len(self.hits)} held-out leak(s) "
            f"({', '.join(kinds)}) detected in {', '.join(locations)}"
        )


class PreviewValidationError(ViewsError):
    """Raised when a preview violates the closed allowlist or size/split limits."""


class PreviewLeakError(PreviewValidationError):
    """Raised when held-out keys or answers appear in a preview."""

    def __init__(self, hits: Sequence[LeakHit]) -> None:
        self.hits = tuple(hits)
        locations = sorted({hit.location for hit in self.hits})
        kinds = sorted({hit.kind.value for hit in self.hits})
        super().__init__(
            f"Preview refused: {len(self.hits)} held-out leak(s) "
            f"({', '.join(kinds)}) detected in {', '.join(locations)}"
        )


@dataclass(frozen=True)
class _CompiledNeedle:
    kind: LeakKind
    digest: str
    casefolded: str
    normalized: str
    hex_lower: str | None
    boundary_pattern: re.Pattern[str] | None
    normalized_boundary_pattern: re.Pattern[str] | None


def _needle_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _compile_needles(
    *,
    held_out_keys: Sequence[str],
    held_out_answers: Sequence[str],
    min_answer_length: int,
) -> tuple[tuple[_CompiledNeedle, ...], int, int, int]:
    compiled: list[_CompiledNeedle] = []
    seen_keys: set[str] = set()
    for raw_key in held_out_keys:
        if not isinstance(raw_key, str):
            continue
        cleaned = raw_key.strip()
        if not cleaned or cleaned in seen_keys:
            continue
        seen_keys.add(cleaned)
        lowered = cleaned.casefold()
        normalized_value = normalise(cleaned)
        short = len(cleaned) < _SHORT_KEY_BOUNDARY_LEN
        boundary_pattern = (
            re.compile(rf"(?<![A-Za-z0-9]){re.escape(lowered)}(?![A-Za-z0-9])")
            if short
            else None
        )
        normalized_boundary = (
            re.compile(
                rf"(?<![A-Za-z0-9]){re.escape(normalized_value)}(?![A-Za-z0-9])"
            )
            if short and normalized_value
            else None
        )
        hex_lower = (
            cleaned.encode("utf-8").hex()
            if len(cleaned) >= _MIN_HEX_NEEDLE_LEN
            else None
        )
        compiled.append(
            _CompiledNeedle(
                kind=LeakKind.HELD_OUT_KEY,
                digest=_needle_digest(cleaned),
                casefolded=lowered,
                normalized=normalized_value,
                hex_lower=hex_lower,
                boundary_pattern=boundary_pattern,
                normalized_boundary_pattern=normalized_boundary,
            )
        )

    seen_answers: set[str] = set()
    checked_answers = 0
    not_checked_answers = 0
    for raw_answer in held_out_answers:
        if not isinstance(raw_answer, str):
            continue
        cleaned = raw_answer.strip()
        if not cleaned or cleaned in seen_answers:
            continue
        seen_answers.add(cleaned)
        if len(cleaned) < min_answer_length:
            not_checked_answers += 1
            continue
        checked_answers += 1
        lowered = cleaned.casefold()
        normalized_raw = normalise(cleaned)
        # Punctuation/LaTeX delimiters can shrink a >=12-char math expression like
        # "\( (1, 2) \)" down to a 3-char normalized token ("1 2"). Never run
        # substring matching on normalized values shorter than min_answer_length.
        normalized_value = (
            normalized_raw if len(normalized_raw) >= min_answer_length else ""
        )
        hex_lower = (
            cleaned.encode("utf-8").hex()
            if len(cleaned) >= _MIN_HEX_NEEDLE_LEN
            else None
        )
        compiled.append(
            _CompiledNeedle(
                kind=LeakKind.HELD_OUT_ANSWER,
                digest=_needle_digest(cleaned),
                casefolded=lowered,
                normalized=normalized_value,
                hex_lower=hex_lower,
                boundary_pattern=None,
                normalized_boundary_pattern=None,
            )
        )

    return tuple(compiled), len(seen_keys), checked_answers, not_checked_answers


def _extract_json_strings(value: Any, output: list[str], *, depth: int = 0) -> None:
    if isinstance(value, str):
        output.append(value)
        if depth < _MAX_NESTED_JSON_DEPTH:
            stripped = value.strip()
            if (stripped.startswith("{") and stripped.endswith("}")) or (
                stripped.startswith("[") and stripped.endswith("]")
            ):
                try:
                    nested = json.loads(stripped)
                except ValueError:
                    nested = None
                if isinstance(nested, (dict, list)):
                    _extract_json_strings(nested, output, depth=depth + 1)
    elif isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(key, str):
                output.append(key)
            _extract_json_strings(item, output, depth=depth)
    elif isinstance(value, list):
        for item in value:
            _extract_json_strings(item, output, depth=depth)


def _extract_python_literals(source: str) -> list[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    literals: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant):
            continue
        if isinstance(node.value, str):
            literals.append(node.value)
        elif isinstance(node.value, bytes):
            literals.append(node.value.decode("utf-8", errors="ignore"))
    return literals


def _decode_base64_payloads(texts: Sequence[str], *, min_decoded_len: int) -> str:
    decoded_parts: list[str] = []
    seen_tokens: set[str] = set()
    for text in texts:
        for match in _BASE64_TOKEN_RE.finditer(text):
            token = match.group(0)
            if token in seen_tokens:
                continue
            seen_tokens.add(token)
            if _SHA256_HEX_RE.fullmatch(token):
                continue
            stripped = token.rstrip("=")
            if len(stripped) % 4 == 1:
                continue
            padded = stripped + ("=" * (-len(stripped) % 4))
            try:
                if "-" in padded or "_" in padded:
                    raw = base64.urlsafe_b64decode(padded)
                else:
                    raw = base64.b64decode(padded, validate=True)
            except (binascii.Error, ValueError):
                continue
            if len(raw) < min_decoded_len:
                continue
            try:
                decoded = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if "\x00" in decoded:
                continue
            decoded_parts.append(decoded)
    return "\n".join(decoded_parts)


def _url_decoded_variants(text: str) -> str:
    if "%" not in text and "+" not in text:
        return ""
    variants: list[str] = []
    once = urllib.parse.unquote(text)
    if once != text:
        variants.append(once)
        if "%" in once:
            twice = urllib.parse.unquote(once)
            if twice != once:
                variants.append(twice)
    plus_once = urllib.parse.unquote_plus(text)
    if plus_once != text and plus_once != once:
        variants.append(plus_once)
    return "\n".join(variants)


def _matches_needle(
    needle: _CompiledNeedle,
    *,
    lowered_text: str,
    normalized_text: str,
) -> str | None:
    if needle.boundary_pattern is not None:
        if needle.boundary_pattern.search(lowered_text) is not None:
            return "plaintext"
    elif needle.casefolded in lowered_text:
        return "plaintext"

    if needle.normalized:
        if needle.normalized_boundary_pattern is not None:
            if needle.normalized_boundary_pattern.search(normalized_text) is not None:
                return "normalized"
        elif needle.normalized in normalized_text:
            return "normalized"

    if needle.hex_lower is not None and needle.hex_lower in lowered_text:
        return "hex"
    return None


def _scan_views_for_location(
    location: str,
    views: Sequence[tuple[str, str]],
    needles: Sequence[_CompiledNeedle],
) -> list[LeakHit]:
    hits: list[LeakHit] = []
    seen: set[tuple[str, LeakKind, str]] = set()
    for encoding, text in views:
        if not text:
            continue
        lowered_text = text.casefold()
        normalized_text = normalise(text)
        for needle in needles:
            dedupe_key = (location, needle.kind, needle.digest)
            if dedupe_key in seen:
                continue
            matched = _matches_needle(
                needle,
                lowered_text=lowered_text,
                normalized_text=normalized_text,
            )
            if matched is None:
                continue
            seen.add(dedupe_key)
            reported_encoding = (
                matched if encoding == "plaintext" else f"{encoding}:{matched}"
            )
            hits.append(
                LeakHit(
                    location=location,
                    kind=needle.kind,
                    encoding=reported_encoding,
                    needle_sha256=needle.digest,
                )
            )
    return hits


def _build_text_views(
    location: str,
    text: str,
    *,
    min_decoded_len: int,
    parse_python: bool = False,
    parse_json: bool = False,
) -> list[tuple[str, str]]:
    views: list[tuple[str, str]] = [("plaintext", text)]
    base64_sources: list[str] = [text]

    if parse_json:
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if parsed is not None:
            extracted: list[str] = []
            _extract_json_strings(parsed, extracted)
            if extracted:
                joined = "\n".join(extracted)
                views.append(("json", joined))
                base64_sources.append(joined)

    if parse_python:
        literals = _extract_python_literals(text)
        if literals:
            joined = "\n".join(literals)
            views.append(("python_ast", joined))
            base64_sources.append(joined)

    url_sources = list(base64_sources)
    url_parts = [
        decoded for source in url_sources if (decoded := _url_decoded_variants(source))
    ]
    if url_parts:
        views.append(("url", "\n".join(url_parts)))

    html_parts = [
        unescaped
        for source in url_sources
        if "&" in source and (unescaped := html.unescape(source)) != source
    ]
    if html_parts:
        views.append(("html", "\n".join(html_parts)))

    base64_decoded = _decode_base64_payloads(
        base64_sources, min_decoded_len=min_decoded_len
    )
    if base64_decoded:
        views.append(("base64", base64_decoded))

    return views


def scan_texts_for_leaks(
    texts: Mapping[str, str],
    *,
    held_out_keys: Sequence[str] = (),
    held_out_answers: Sequence[str] = (),
    min_answer_length: int = MIN_LEAK_ANSWER_LENGTH,
) -> LeakScanResult:
    """Search named text fields for held-out keys and answers across encodings."""
    needles, checked_keys, checked_answers, not_checked = _compile_needles(
        held_out_keys=held_out_keys,
        held_out_answers=held_out_answers,
        min_answer_length=min_answer_length,
    )
    if not needles:
        return LeakScanResult(
            hits=(),
            checked_keys=checked_keys,
            checked_answers=checked_answers,
            not_checked_answers=not_checked,
        )

    min_decoded_len = min(len(needle.casefolded) for needle in needles)
    all_hits: list[LeakHit] = []
    for location in sorted(texts):
        content = texts[location]
        stripped = content.lstrip()
        parse_json = stripped.startswith(("{", "["))
        views = _build_text_views(
            location,
            content,
            min_decoded_len=min_decoded_len,
            parse_json=parse_json,
        )
        all_hits.extend(_scan_views_for_location(location, views, needles))

    return LeakScanResult(
        hits=tuple(all_hits),
        checked_keys=checked_keys,
        checked_answers=checked_answers,
        not_checked_answers=not_checked,
    )


def scan_directory_for_leaks(
    root: str | Path,
    *,
    held_out_keys: Sequence[str] = (),
    held_out_answers: Sequence[str] = (),
    min_answer_length: int = MIN_LEAK_ANSWER_LENGTH,
) -> LeakScanResult:
    """Search every file and relative path beneath ``root`` for held-out leaks."""
    resolved_root = Path(root).resolve()
    needles, checked_keys, checked_answers, not_checked = _compile_needles(
        held_out_keys=held_out_keys,
        held_out_answers=held_out_answers,
        min_answer_length=min_answer_length,
    )
    if not needles:
        return LeakScanResult(
            hits=(),
            checked_keys=checked_keys,
            checked_answers=checked_answers,
            not_checked_answers=not_checked,
        )

    min_decoded_len = min(len(needle.casefolded) for needle in needles)
    all_hits: list[LeakHit] = []

    for file_path in sorted(resolved_root.rglob("*")):
        if file_path.is_symlink() or not file_path.is_file():
            continue
        rel_path = file_path.relative_to(resolved_root).as_posix()
        raw_bytes = file_path.read_bytes()
        text = raw_bytes.decode("utf-8", errors="replace")
        suffix = file_path.suffix.lower()
        views: list[tuple[str, str]] = [("path", rel_path)]
        views.extend(
            _build_text_views(
                rel_path,
                text,
                min_decoded_len=min_decoded_len,
                parse_json=(suffix == ".json"),
                parse_python=(suffix == ".py"),
            )
        )
        all_hits.extend(_scan_views_for_location(rel_path, views, needles))

    return LeakScanResult(
        hits=tuple(all_hits),
        checked_keys=checked_keys,
        checked_answers=checked_answers,
        not_checked_answers=not_checked,
    )


def _iter_nested_strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _iter_nested_strings(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _iter_nested_strings(item)


def _read_split_assignments(suite_root: Path) -> tuple[dict[str, str], set[str]]:
    splits_path = suite_root / SPLITS
    if splits_path.is_symlink():
        raise PublicSuiteError(
            f"Symlink is not allowed for {SPLITS} in suite {suite_root}"
        )
    declared = read_splits(suite_root)
    if declared is None:
        raise PublicSuiteError(
            f"Full suite at {suite_root} declares no {SPLITS}; cannot separate train and held-out tasks"
        )
    split_map = dict(declared[1])
    historical_held_out: set[str] = {
        key for key, split_name in split_map.items() if split_name != TRAIN
    }
    raw = json.loads(splits_path.read_text(encoding="utf-8"))
    raw_assignments = raw.get("assignments")
    if isinstance(raw_assignments, Mapping):
        for key, split_name in raw_assignments.items():
            if isinstance(key, str) and split_name != TRAIN:
                historical_held_out.add(key)
    return split_map, historical_held_out


def _extract_suite_held_out_answers(
    environment_root: Path,
    full_suite_root: Path,
    held_out_entries: Sequence[SuiteScenario],
) -> tuple[str, ...]:
    if not held_out_entries:
        return ()

    tools = load_tools(environment_root)
    mutating_tools = {tool.name for tool in tools if tool.mutates_state}

    base_texts: list[str] = []
    for filename in (TOOLS, POLICY):
        path = environment_root / filename
        if path.is_file():
            base_texts.append(path.read_text(encoding="utf-8", errors="ignore"))
    base_index = TextIndex(base_texts)

    world_index: TextIndex | None = None
    world_dir = environment_root / WORLD
    if world_dir.is_dir():
        world = restore(world_dir)
        try:
            world_index = TextIndex.from_world_state(world.state())
        finally:
            world.close()

    extracted: list[str] = []
    seen: set[str] = set()

    for entry in held_out_entries:
        scenario = read_folder(full_suite_root, Path(entry.path).name)
        if scenario is None:
            continue
        persona_values = (
            scenario.persona.model_dump()
            if hasattr(scenario.persona, "model_dump")
            else (scenario.persona or {})
        )
        person_sources = [
            str(scenario.instruction or ""),
            *_strings(scenario.variables or {}),
            *(
                text
                for key, value in persona_values.items()
                if key != "initial_message"
                for text in _strings(value)
            ),
        ]
        person_tokens = [
            _tokens(text) for text in dict.fromkeys(person_sources) if text
        ]

        for step in scenario.solution or ():
            selected_arguments: list[Any] = []
            if step.fixed is None or step.tool in mutating_tools:
                selected_arguments.append(step.arguments)
            else:
                fixed_step = reference_of([step])[0]
                selected_arguments.append(fixed_step.get("arguments") or {})
            if step.environment_arguments:
                selected_arguments.append(step.environment_arguments)

            for payload in selected_arguments:
                for candidate in _iter_nested_strings(payload):
                    cleaned = candidate.strip()
                    if not cleaned or cleaned.startswith("$") or cleaned in seen:
                        continue
                    needle_tokens = _tokens(cleaned)
                    if not needle_tokens:
                        continue
                    if any(_contains(tokens, needle_tokens) >= 0 for tokens in person_tokens):
                        continue
                    if world_index is not None and world_index.contains_tokens(needle_tokens):
                        continue
                    if base_index.contains_tokens(needle_tokens):
                        continue
                    seen.add(cleaned)
                    extracted.append(cleaned)

    return tuple(extracted)


def _copy_dir_no_symlinks(
    source: Path,
    destination: Path,
    *,
    skip_junk: bool = False,
) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    for item in sorted(source.iterdir(), key=lambda entry: entry.name):
        if item.is_symlink():
            raise PublicSuiteError(
                f"Symlink is not allowed while copying directory: {item}"
            )
        if item.is_dir():
            if skip_junk and item.name in SKIPPED_DIR_NAMES:
                continue
            _copy_dir_no_symlinks(item, destination / item.name, skip_junk=skip_junk)
        elif item.is_file():
            if skip_junk and (
                item.name in SKIPPED_FILE_NAMES
                or item.name.endswith(SKIPPED_FILE_SUFFIXES)
                or _is_appledouble(item)
            ):
                continue
            shutil.copyfile(item, destination / item.name)
        else:
            raise PublicSuiteError(
                f"Unsupported non-regular file while copying directory: {item}"
            )


def _paths_overlap(first: Path, second: Path) -> bool:
    return first == second or first in second.parents or second in first.parents


def _commit_staged_directory(
    staging: Path,
    destination: Path,
    *,
    overwrite: bool,
) -> None:
    if destination.exists() and not destination.is_dir():
        raise NotADirectoryError(
            f"Public suite destination is not a directory: {destination}"
        )
    if destination.exists() and any(destination.iterdir()):
        is_existing_suite = (destination / SUITE_MANIFEST).is_file()
        if not overwrite and not is_existing_suite:
            raise FileExistsError(
                f"Destination directory is not empty: {destination}"
            )

    destination.parent.mkdir(parents=True, exist_ok=True)
    sibling_new = Path(
        tempfile.mkdtemp(prefix=f".{destination.name}-new-", dir=destination.parent)
    )
    backup: Path | None = None
    try:
        _copy_dir_no_symlinks(staging, sibling_new)
        if destination.exists():
            backup = Path(
                tempfile.mkdtemp(
                    prefix=f".{destination.name}-old-", dir=destination.parent
                )
            )
            backup.rmdir()
            os.replace(destination, backup)
        os.replace(sibling_new, destination)
    except BaseException:
        if sibling_new.exists():
            shutil.rmtree(sibling_new, ignore_errors=True)
        if backup is not None and backup.exists() and not destination.exists():
            os.replace(backup, destination)
        raise
    else:
        if backup is not None and backup.exists():
            shutil.rmtree(backup, ignore_errors=True)


def _narrow_policy_profile(
    profile: PolicyProfile,
    train_sub_goals: Sequence[Sequence[str]],
    kept_sub_goal_names: set[str],
) -> PolicyProfile:
    narrowed = graded_rules(profile, train_sub_goals)
    return narrowed.model_copy(
        update={
            "scored_agent_rules": {
                rule: [
                    goal_name
                    for goal_name in goal_names
                    if goal_name in kept_sub_goal_names
                ]
                for rule, goal_names in narrowed.scored_agent_rules.items()
            }
        }
    )


def _filter_actors_file(
    source_actors: Path,
    destination_actors: Path,
    referenced_actor_ids: set[str],
) -> None:
    raw = json.loads(source_actors.read_text(encoding="utf-8"))
    if isinstance(raw, Mapping) and isinstance(raw.get("actors"), list):
        filtered = dict(raw)
        filtered["actors"] = [
            actor
            for actor in raw["actors"]
            if isinstance(actor, Mapping) and actor.get("id") in referenced_actor_ids
        ]
        destination_actors.write_text(
            json.dumps(filtered, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )


def _load_suite_policy_profile(
    suite_root: Path,
    full_suite: SuiteReleaseV1 | None,
) -> PolicyProfile | None:
    if full_suite is not None:
        return full_suite.policy_profile
    profile_path = suite_root / _POLICY_PROFILE_FILENAME
    if profile_path.is_symlink():
        raise PublicSuiteError(
            f"Symlink is not allowed for {_POLICY_PROFILE_FILENAME}: {profile_path}"
        )
    if profile_path.is_file():
        return PolicyProfile.model_validate(
            json.loads(profile_path.read_text(encoding="utf-8"))
        )
    manifest_path = suite_root / SUITE_MANIFEST
    if manifest_path.is_file() and not manifest_path.is_symlink():
        raw_suite = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(raw_suite, Mapping) and isinstance(
            raw_suite.get("policy_profile"), Mapping
        ):
            return PolicyProfile.model_validate(raw_suite["policy_profile"])
    return None


def extract_train_only_suite(
    full_suite_root: str | Path,
    destination: str | Path,
    *,
    full_suite: SuiteReleaseV1 | None = None,
    environment_root: str | Path | None = None,
    held_out_keys: Sequence[str] = (),
    held_out_answers: Sequence[str] = (),
    min_answer_length: int = MIN_LEAK_ANSWER_LENGTH,
    require_train: bool = True,
    write_policy_profile: bool = True,
    scan_leaks: bool = True,
) -> ExtractedTrainSuite:
    """Copy ONLY train scenarios, narrowed sub-goals/actors/policy profile, and scan for leaks."""
    resolved_full = Path(full_suite_root).resolve()
    resolved_dest = Path(destination).resolve()
    resolved_dest.mkdir(parents=True, exist_ok=True)

    split_map, historical_held_out = _read_split_assignments(resolved_full)

    if full_suite is not None:
        sorted_entries = sorted(
            full_suite.scenarios, key=lambda entry: (entry.path, entry.key)
        )
    else:
        scenarios_src = resolved_full / SCENARIOS
        if scenarios_src.is_symlink():
            raise PublicSuiteError(
                f"Symlink is not allowed for {SCENARIOS}: {scenarios_src}"
            )
        discovered: list[SuiteScenario] = []
        if scenarios_src.is_dir():
            for folder in sorted(scenarios_src.iterdir(), key=lambda entry: entry.name):
                if folder.is_symlink():
                    raise PublicSuiteError(
                        f"Symlink scenario directory is not allowed: {folder}"
                    )
                if not folder.is_dir():
                    continue
                scenario = read_folder(resolved_full, folder.name)
                if scenario is None:
                    continue
                discovered.append(
                    SuiteScenario(
                        key=scenario.scenario_key,
                        path=f"{SCENARIOS}/{folder.name}",
                        origin=ScenarioOrigin.BASE,
                    )
                )
        sorted_entries = sorted(discovered, key=lambda entry: (entry.path, entry.key))

    train_entries = [
        entry for entry in sorted_entries if split_map.get(entry.key) == TRAIN
    ]
    held_out_entries = [
        entry for entry in sorted_entries if split_map.get(entry.key) != TRAIN
    ]
    if require_train and not train_entries:
        raise PublicSuiteError(
            "Full suite contains no train tasks; cannot build a train-only public suite"
        )

    all_held_out_keys = tuple(
        sorted(
            historical_held_out
            | {entry.key for entry in held_out_entries}
            | {Path(entry.path).name for entry in held_out_entries}
            | {
                key.strip()
                for key in held_out_keys
                if isinstance(key, str) and key.strip()
            }
        )
    )

    extracted_answers: tuple[str, ...] = ()
    if environment_root is not None and held_out_entries:
        resolved_env = Path(environment_root).resolve()
        try:
            extracted_answers = _extract_suite_held_out_answers(
                resolved_env, resolved_full, held_out_entries
            )
        except (ReleaseError, OSError):
            if full_suite is not None:
                raise
    all_held_out_answers = tuple(
        dict.fromkeys([*extracted_answers, *held_out_answers])
    )

    for entry in train_entries:
        _copy_dir_no_symlinks(
            resolved_full / entry.path,
            resolved_dest / entry.path,
            skip_junk=(full_suite is None),
        )

    simulator_source = resolved_full / SIMULATOR
    if simulator_source.is_symlink():
        raise PublicSuiteError(f"Symlink is not allowed for {SIMULATOR}: {simulator_source}")
    if simulator_source.is_file():
        shutil.copyfile(simulator_source, resolved_dest / SIMULATOR)

    train_scenarios = []
    referenced_actor_ids: set[str] = set()
    for entry in train_entries:
        scenario = read_folder(resolved_dest, Path(entry.path).name)
        if scenario is None:
            raise PublicSuiteError(
                f"Copied train scenario missing scenario.json: {entry.path}"
            )
        train_scenarios.append(scenario)
        for actor in getattr(scenario, "actors", None) or ():
            actor_id = getattr(actor, "id", None)
            if actor_id:
                referenced_actor_ids.add(str(actor_id))
        starts_with = getattr(scenario, "starts_with", None)
        if starts_with is not None and getattr(starts_with, "actor", None):
            referenced_actor_ids.add(str(starts_with.actor))

    actors_source = resolved_full / _ACTORS_FILENAME
    if actors_source.is_symlink():
        raise PublicSuiteError(
            f"Symlink is not allowed for {_ACTORS_FILENAME}: {actors_source}"
        )
    if actors_source.is_file():
        _filter_actors_file(
            actors_source, resolved_dest / _ACTORS_FILENAME, referenced_actor_ids
        )

    train_sub_goal_names = {
        goal_name
        for scenario in train_scenarios
        for goal_name in scenario.sub_goals
    }
    sub_goals_source = resolved_full / SUB_GOALS
    if sub_goals_source.is_symlink():
        raise PublicSuiteError(
            f"Symlink is not allowed for {SUB_GOALS}: {sub_goals_source}"
        )
    kept_sub_goals: tuple[str, ...] = ()
    dropped_sub_goals: tuple[str, ...] = ()
    kept_sub_goal_set: set[str] = set()
    if sub_goals_source.is_file():
        raw_catalogue = json.loads(sub_goals_source.read_text(encoding="utf-8"))
        raw_sub_goals = raw_catalogue.get("sub_goals") or []
        kept_entries = [
            goal
            for goal in raw_sub_goals
            if isinstance(goal, Mapping) and goal.get("name") in train_sub_goal_names
        ]
        kept_sub_goals = tuple(str(goal["name"]) for goal in kept_entries)
        kept_sub_goal_set = set(kept_sub_goals)
        dropped_sub_goals = tuple(
            str(goal["name"])
            for goal in raw_sub_goals
            if isinstance(goal, Mapping)
            and isinstance(goal.get("name"), str)
            and goal["name"] not in kept_sub_goal_set
        )
        filtered_catalogue = dict(raw_catalogue)
        filtered_catalogue["sub_goals"] = kept_entries
        (resolved_dest / SUB_GOALS).write_text(
            json.dumps(filtered_catalogue, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    elif full_suite is not None:
        raise PublicSuiteError(f"Full suite at {resolved_full} is missing {SUB_GOALS}")

    if train_entries:
        train_splits = {entry.key: TRAIN for entry in train_entries}
        (resolved_dest / SPLITS).write_bytes(dump_splits(train_splits))

    source_profile = _load_suite_policy_profile(resolved_full, full_suite)
    narrowed_profile: PolicyProfile | None = None
    if source_profile is not None:
        narrowed_profile = _narrow_policy_profile(
            source_profile,
            [scenario.sub_goals for scenario in train_scenarios],
            kept_sub_goal_set,
        )
        if write_policy_profile:
            (resolved_dest / _POLICY_PROFILE_FILENAME).write_text(
                json.dumps(
                    narrowed_profile.model_dump(mode="json"),
                    indent=2,
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )

    not_checked = 0
    if scan_leaks:
        scan = scan_directory_for_leaks(
            resolved_dest,
            held_out_keys=all_held_out_keys,
            held_out_answers=all_held_out_answers,
            min_answer_length=min_answer_length,
        )
        if scan.hits:
            raise PublicSuiteLeakError(scan.hits)
        not_checked = scan.not_checked_answers

    return ExtractedTrainSuite(
        train_keys=tuple(entry.key for entry in train_entries),
        held_out_keys=tuple(sorted(entry.key for entry in held_out_entries)),
        all_held_out_keys=all_held_out_keys,
        all_held_out_answers=all_held_out_answers,
        kept_sub_goals=kept_sub_goals,
        dropped_sub_goals=dropped_sub_goals,
        narrowed_policy_profile=narrowed_profile,
        train_entries=tuple(train_entries),
        held_out_entries=tuple(held_out_entries),
        not_checked_answers=not_checked,
    )


def public_suite(
    environment_root: str | Path,
    full_suite_root: str | Path,
    destination: str | Path,
    *,
    name: str | None = None,
    metadata: Mapping[str, JsonValue] | None = None,
    postgres_dsn: str | None = None,
    on_progress: Callable[[str, int, int], None] | None = None,
    held_out_keys: Sequence[str] = (),
    held_out_answers: Sequence[str] = (),
    min_answer_length: int = MIN_LEAK_ANSWER_LENGTH,
    overwrite: bool = False,
) -> PublicSuiteResult:
    """Seal a train-only public suite derived from a sealed full suite release."""
    resolved_env = Path(environment_root).resolve()
    resolved_full = Path(full_suite_root).resolve()
    resolved_dest = Path(destination).resolve()

    if _paths_overlap(resolved_dest, resolved_env) or _paths_overlap(
        resolved_dest, resolved_full
    ):
        raise PublicSuiteError(
            "Public suite destination must be separate from environment_root and full_suite_root"
        )
    if resolved_dest.exists():
        if not resolved_dest.is_dir():
            raise NotADirectoryError(
                f"Public suite destination is not a directory: {resolved_dest}"
            )
        if (
            any(resolved_dest.iterdir())
            and not overwrite
            and not (resolved_dest / SUITE_MANIFEST).is_file()
        ):
            raise FileExistsError(
                f"Destination directory is not empty: {resolved_dest}"
            )

    environment = load_environment_release(resolved_env)
    full_suite = load_suite_release(resolved_full)
    if full_suite.environment.digest != environment.digest:
        raise PublicSuiteError(
            f"Full suite environment digest {full_suite.environment.digest} "
            f"does not match environment release {environment.digest}"
        )

    public_name = (
        name
        if name is not None
        else (
            full_suite.name
            if full_suite.name.endswith("_public")
            else f"{full_suite.name}_public"
        )
    )

    with tempfile.TemporaryDirectory(prefix="alk-public-suite-") as scratch_dir:
        staging = Path(scratch_dir)

        extracted = extract_train_only_suite(
            resolved_full,
            staging,
            full_suite=full_suite,
            environment_root=resolved_env,
            held_out_keys=held_out_keys,
            held_out_answers=held_out_answers,
            min_answer_length=min_answer_length,
            require_train=True,
            write_policy_profile=False,
            scan_leaks=False,
        )
        assert extracted.narrowed_policy_profile is not None

        public_scenarios = [
            SuiteScenario(
                key=entry.key,
                path=entry.path,
                origin=ScenarioOrigin.BASE,
            )
            for entry in extracted.train_entries
        ]
        sealed = seal_suite_release(
            staging,
            name=public_name,
            environment_root=resolved_env,
            scenarios=public_scenarios,
            parent_root=None,
            policy_profile=extracted.narrowed_policy_profile,
            derived_from=full_suite.digest,
            metadata=metadata,
            postgres_dsn=postgres_dsn,
            on_progress=on_progress,
        )
        if sealed.parent is not None:
            raise PublicSuiteError(
                "Public suite must not set parent; expected root suite with derived_from"
            )
        if sealed.provenance.derived_from != full_suite.digest:
            raise PublicSuiteError(
                "Public suite provenance.derived_from does not match full suite digest"
            )

        scan = scan_directory_for_leaks(
            staging,
            held_out_keys=extracted.all_held_out_keys,
            held_out_answers=extracted.all_held_out_answers,
            min_answer_length=min_answer_length,
        )
        if scan.hits:
            raise PublicSuiteLeakError(scan.hits)

        _commit_staged_directory(staging, resolved_dest, overwrite=overwrite)

    return PublicSuiteResult(
        release=sealed,
        destination=resolved_dest,
        source_suite_digest=full_suite.digest,
        train_keys=extracted.train_keys,
        held_out_keys=extracted.held_out_keys,
        kept_sub_goals=extracted.kept_sub_goals,
        dropped_sub_goals=extracted.dropped_sub_goals,
        not_checked_answers=scan.not_checked_answers,
    )


def _humanize_identifier(identifier: str) -> str:
    cleaned = identifier.replace("-", " ").replace("_", " ").strip()
    if not cleaned:
        return identifier
    return cleaned[0].upper() + cleaned[1:]


def _dedupe_strings(values: Sequence[str | Enum], *, field_name: str) -> list[str]:
    if isinstance(values, (str, bytes)):
        raise PreviewValidationError(f"{field_name} must be a sequence of strings")
    result: list[str] = []
    seen: set[str] = set()
    for item in values:
        text = item.value if isinstance(item, Enum) else item
        if not isinstance(text, str):
            raise PreviewValidationError(
                f"Every entry in {field_name} must be a string"
            )
        if text not in seen:
            seen.add(text)
            result.append(text)
    return result


def build_withheld_summary(
    *,
    test_tasks: int,
    kinds: Sequence[WithheldKind | str],
    answer_exposure: AnswerExposure | str,
) -> WithheldSummary:
    """Validate and construct an allowlisted ``WithheldSummary``."""
    if isinstance(test_tasks, bool) or not isinstance(test_tasks, int) or test_tasks < 0:
        raise PreviewValidationError(
            f"withheld.test_tasks must be a non-negative integer, got {test_tasks!r}"
        )
    if isinstance(kinds, (str, bytes)):
        raise PreviewValidationError("withheld.kinds must be a sequence of WithheldKind values")

    validated_kinds: list[str] = []
    seen_kinds: set[str] = set()
    for item in kinds:
        try:
            kind_enum = item if isinstance(item, WithheldKind) else WithheldKind(item)
        except ValueError as exc:
            raise PreviewValidationError(
                f"Unknown withheld kind {item!r}; allowed: "
                f"{[member.value for member in WithheldKind]}"
            ) from exc
        if kind_enum.value not in seen_kinds:
            seen_kinds.add(kind_enum.value)
            validated_kinds.append(kind_enum.value)

    try:
        exposure_enum = (
            answer_exposure
            if isinstance(answer_exposure, AnswerExposure)
            else AnswerExposure(answer_exposure)
        )
    except ValueError as exc:
        raise PreviewValidationError(
            f"Invalid answer_exposure {answer_exposure!r}; allowed: "
            f"{[member.value for member in AnswerExposure]}"
        ) from exc

    exposure_literal: Literal["withheld", "public_upstream"] = (
        "withheld"
        if exposure_enum is AnswerExposure.WITHHELD
        else "public_upstream"
    )
    return WithheldSummary(
        test_tasks=test_tasks,
        kinds=validated_kinds,
        answer_exposure=exposure_literal,
    )


def _validate_withheld_mapping(raw: Mapping[str, Any]) -> WithheldSummary:
    if not isinstance(raw, Mapping):
        raise PreviewValidationError("withheld must be a mapping")
    keys = set(raw.keys())
    if keys != WITHHELD_SUMMARY_FIELDS:
        raise PreviewValidationError(
            f"withheld keys must be {sorted(WITHHELD_SUMMARY_FIELDS)}, got {sorted(keys)}"
        )
    return build_withheld_summary(
        test_tasks=raw["test_tasks"],
        kinds=raw["kinds"],
        answer_exposure=raw["answer_exposure"],
    )


def _serialize_preview_bytes(preview: Mapping[str, Any]) -> bytes:
    return json.dumps(preview, ensure_ascii=False, sort_keys=True).encode("utf-8")


def _preview_texts(preview: EnvPreview) -> dict[str, str]:
    texts: dict[str, str] = {}
    for index, card in enumerate(preview["tasks"]):
        texts[f"tasks[{index}].id"] = card["id"]
        texts[f"tasks[{index}].title"] = card["title"]
        texts[f"tasks[{index}].instruction"] = card["instruction"]
        texts[f"tasks[{index}].category"] = card["category"]
        if card["modalities"]:
            texts[f"tasks[{index}].modalities"] = "\n".join(card["modalities"])
        if card["tools"]:
            texts[f"tasks[{index}].tools"] = "\n".join(card["tools"])
    texts["preview_json"] = _serialize_preview_bytes(preview).decode("utf-8")
    return texts


def validate_preview(
    preview: Mapping[str, Any],
    *,
    held_out_keys: Sequence[str] = (),
    held_out_answers: Sequence[str] = (),
    min_answer_length: int = MIN_LEAK_ANSWER_LENGTH,
) -> EnvPreview:
    """Strictly validate a preview against the closed allowlist, caps, and leak rules."""
    if not isinstance(preview, Mapping):
        raise PreviewValidationError("preview must be a mapping")
    top_keys = set(preview.keys())
    if top_keys != ENV_PREVIEW_FIELDS:
        raise PreviewValidationError(
            f"preview keys must be {sorted(ENV_PREVIEW_FIELDS)}, got {sorted(top_keys)}"
        )

    validated_withheld = _validate_withheld_mapping(preview["withheld"])

    raw_tasks = preview["tasks"]
    if not isinstance(raw_tasks, list):
        raise PreviewValidationError("preview.tasks must be a list")
    if len(raw_tasks) > MAX_PREVIEW_TASKS:
        raise PreviewValidationError(
            f"preview.tasks has {len(raw_tasks)} items; maximum is {MAX_PREVIEW_TASKS}"
        )

    validated_cards: list[TaskCard] = []
    for index, raw_card in enumerate(raw_tasks):
        if not isinstance(raw_card, Mapping):
            raise PreviewValidationError(f"tasks[{index}] must be a mapping")
        card_keys = set(raw_card.keys())
        if card_keys != TASK_CARD_FIELDS:
            raise PreviewValidationError(
                f"tasks[{index}] keys must be {sorted(TASK_CARD_FIELDS)}, got {sorted(card_keys)}"
            )

        task_id = raw_card["id"]
        if not isinstance(task_id, str) or not task_id.strip():
            raise PreviewValidationError(f"tasks[{index}].id must be a non-empty string")
        title = raw_card["title"]
        if not isinstance(title, str):
            raise PreviewValidationError(f"tasks[{index}].title must be a string")
        if "<" in title or ">" in title:
            raise PreviewValidationError(
                f"tasks[{index}].title must be plain text and must not contain '<' or '>'"
            )
        split_value = raw_card["split"]
        if split_value != TRAIN:
            raise PreviewValidationError(
                f"tasks[{index}].split must be {TRAIN!r}, got {split_value!r}"
            )
        instruction = raw_card["instruction"]
        if not isinstance(instruction, str):
            raise PreviewValidationError(f"tasks[{index}].instruction must be a string")
        if len(instruction) > MAX_INSTRUCTION_CHARS:
            raise PreviewValidationError(
                f"tasks[{index}].instruction length ({len(instruction)}) "
                f"exceeds maximum {MAX_INSTRUCTION_CHARS}"
            )
        category = raw_card["category"]
        if not isinstance(category, str):
            raise PreviewValidationError(f"tasks[{index}].category must be a string")

        raw_modalities = raw_card["modalities"]
        if not isinstance(raw_modalities, list) or not all(
            isinstance(item, str) for item in raw_modalities
        ):
            raise PreviewValidationError(
                f"tasks[{index}].modalities must be a list of strings"
            )
        raw_tools = raw_card["tools"]
        if not isinstance(raw_tools, list) or not all(
            isinstance(item, str) for item in raw_tools
        ):
            raise PreviewValidationError(
                f"tasks[{index}].tools must be a list of strings"
            )

        validated_cards.append(
            TaskCard(
                id=task_id,
                title=title,
                split="train",
                instruction=instruction,
                category=category,
                modalities=list(raw_modalities),
                tools=list(raw_tools),
            )
        )

    validated: EnvPreview = {
        "tasks": validated_cards,
        "withheld": validated_withheld,
    }
    encoded_bytes = _serialize_preview_bytes(validated)
    if len(encoded_bytes) > MAX_PREVIEW_BYTES:
        raise PreviewValidationError(
            f"Serialized preview size ({len(encoded_bytes)} bytes) "
            f"exceeds maximum {MAX_PREVIEW_BYTES} bytes (256 KiB)"
        )

    if held_out_keys or held_out_answers:
        scan = scan_texts_for_leaks(
            _preview_texts(validated),
            held_out_keys=held_out_keys,
            held_out_answers=held_out_answers,
            min_answer_length=min_answer_length,
        )
        if scan.hits:
            raise PreviewLeakError(scan.hits)

    return validated


def _card_from_input(
    item: Task | Mapping[str, Any],
    *,
    index: int,
    default_modalities: Sequence[str],
    default_tools: Sequence[str],
    default_category: str,
    max_instruction_chars: int,
) -> TaskCard:
    if isinstance(item, Task):
        if not isinstance(item.id, str) or not item.id.strip():
            raise PreviewValidationError(f"tasks[{index}].id must be a non-empty string")
        task_id = item.id
        split_value = item.split
        raw_instruction = item.prompt
        title = _humanize_identifier(task_id)
        category = default_category
        modalities = list(default_modalities)
        tools = list(default_tools)
    elif isinstance(item, Mapping):
        raw_id = item.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise PreviewValidationError(f"tasks[{index}].id must be a non-empty string")
        task_id = raw_id

        split_value = item.get("split")
        raw_instruction = (
            item["instruction"]
            if "instruction" in item and item["instruction"] is not None
            else item.get("prompt", "")
        )
        if not isinstance(raw_instruction, str):
            raise PreviewValidationError(
                f"tasks[{index}].instruction must be a string"
            )

        raw_title = item.get("title")
        if raw_title is None:
            title = _humanize_identifier(task_id)
        elif isinstance(raw_title, str):
            title = raw_title
        else:
            raise PreviewValidationError(f"tasks[{index}].title must be a string")

        raw_category = item.get("category")
        if raw_category is None:
            category = default_category
        elif isinstance(raw_category, str):
            category = raw_category
        else:
            raise PreviewValidationError(f"tasks[{index}].category must be a string")

        raw_modalities = item.get("modalities")
        modalities = (
            _dedupe_strings(raw_modalities, field_name=f"tasks[{index}].modalities")
            if raw_modalities is not None
            else list(default_modalities)
        )

        raw_tools = item.get("tools")
        tools = (
            _dedupe_strings(raw_tools, field_name=f"tasks[{index}].tools")
            if raw_tools is not None
            else list(default_tools)
        )
    else:
        raise PreviewValidationError(
            f"tasks[{index}] must be a Task or mapping, got {type(item).__name__}"
        )

    if split_value != TRAIN:
        raise PreviewValidationError(
            f"Held-out task {task_id!r} with split {split_value!r} is not allowed in preview; "
            f"only {TRAIN!r} tasks may be previewed"
        )

    return TaskCard(
        id=task_id,
        title=title,
        split="train",
        instruction=raw_instruction[:max_instruction_chars],
        category=category,
        modalities=modalities,
        tools=tools,
    )


def build_preview(
    tasks: Sequence[Task | Mapping[str, Any]],
    *,
    withheld: WithheldSummary | Mapping[str, Any],
    default_modalities: Sequence[str | EnvModality] = (),
    default_tools: Sequence[str] = (),
    default_category: str = "",
    held_out_keys: Sequence[str] = (),
    held_out_answers: Sequence[str] = (),
    min_answer_length: int = MIN_LEAK_ANSWER_LENGTH,
    max_tasks: int = MAX_PREVIEW_TASKS,
    max_bytes: int = MAX_PREVIEW_BYTES,
    max_instruction_chars: int = MAX_INSTRUCTION_CHARS,
) -> EnvPreview:
    """Build an allowlisted, size-bounded, leak-checked train-only preview."""
    if max_tasks < 0 or max_tasks > MAX_PREVIEW_TASKS:
        raise PreviewValidationError(
            f"max_tasks must be between 0 and {MAX_PREVIEW_TASKS}, got {max_tasks}"
        )
    if max_bytes < 1 or max_bytes > MAX_PREVIEW_BYTES:
        raise PreviewValidationError(
            f"max_bytes must be between 1 and {MAX_PREVIEW_BYTES}, got {max_bytes}"
        )
    if max_instruction_chars < 0 or max_instruction_chars > MAX_INSTRUCTION_CHARS:
        raise PreviewValidationError(
            f"max_instruction_chars must be between 0 and {MAX_INSTRUCTION_CHARS}, "
            f"got {max_instruction_chars}"
        )

    validated_withheld = _validate_withheld_mapping(withheld)
    normalized_modalities = _dedupe_strings(
        default_modalities, field_name="default_modalities"
    )
    normalized_tools = _dedupe_strings(default_tools, field_name="default_tools")

    # Validate every supplied task first so held-out tasks cannot hide past the cap.
    all_cards = [
        _card_from_input(
            item,
            index=index,
            default_modalities=normalized_modalities,
            default_tools=normalized_tools,
            default_category=default_category,
            max_instruction_chars=max_instruction_chars,
        )
        for index, item in enumerate(tasks)
    ]

    kept_cards: list[TaskCard] = []
    empty_size = len(
        _serialize_preview_bytes({"tasks": [], "withheld": validated_withheld})
    )
    if empty_size > max_bytes:
        raise PreviewValidationError(
            f"Empty preview envelope ({empty_size} bytes) exceeds max_bytes ({max_bytes})"
        )

    for card in all_cards[:max_tasks]:
        candidate: EnvPreview = {
            "tasks": [*kept_cards, card],
            "withheld": validated_withheld,
        }
        if len(_serialize_preview_bytes(candidate)) > max_bytes:
            break
        kept_cards.append(card)

    preview: EnvPreview = {
        "tasks": kept_cards,
        "withheld": validated_withheld,
    }
    return validate_preview(
        preview,
        held_out_keys=held_out_keys,
        held_out_answers=held_out_answers,
        min_answer_length=min_answer_length,
    )


def to_catalog_preview(
    preview: EnvPreview,
) -> tuple[CatalogPreview, CatalogWithheld, Literal["withheld", "public_upstream"]]:
    """Project a validated ``EnvPreview`` onto ``env-catalog.v1.schema.json`` fields."""
    validated = validate_preview(preview)
    catalog_preview: CatalogPreview = {"tasks": validated["tasks"]}
    catalog_withheld: CatalogWithheld = {
        "test_tasks": validated["withheld"]["test_tasks"],
        "kinds": validated["withheld"]["kinds"],
    }
    return catalog_preview, catalog_withheld, validated["withheld"]["answer_exposure"]


def build_release_pair_preview(
    environment_root: str | Path,
    suite_root: str | Path,
    *,
    answer_exposure: AnswerExposure | str = AnswerExposure.WITHHELD,
    modalities: Sequence[str | EnvModality] | None = None,
    withheld_kinds: Sequence[WithheldKind | str] | None = None,
    extra_held_out_keys: Sequence[str] = (),
    extra_held_out_answers: Sequence[str] = (),
    min_answer_length: int = MIN_LEAK_ANSWER_LENGTH,
) -> EnvPreview:
    """Build an allowlisted train-only preview from a sealed release pair."""
    resolved_env = Path(environment_root).resolve()
    resolved_suite = Path(suite_root).resolve()

    environment = load_environment_release(resolved_env)
    suite = load_suite_release(resolved_suite)
    if suite.environment.digest != environment.digest:
        raise PreviewValidationError(
            f"Suite environment digest {suite.environment.digest} "
            f"does not match environment release {environment.digest}"
        )

    split_map, historical_held_out = _read_split_assignments(resolved_suite)
    sorted_entries = sorted(
        suite.scenarios, key=lambda entry: (entry.path, entry.key)
    )
    train_entries = [
        entry for entry in sorted_entries if split_map.get(entry.key) == TRAIN
    ]
    held_out_entries = [
        entry for entry in sorted_entries if split_map.get(entry.key) != TRAIN
    ]

    env_tool_names = sorted(
        {tool.name for tool in load_tools(resolved_env)}
        | attached_tool_names(resolved_env)
    )
    if modalities is not None:
        resolved_modalities: Sequence[str | EnvModality] = modalities
    elif is_site_release(resolved_env):
        resolved_modalities = (EnvModality.BROWSER, EnvModality.TEXT)
    elif env_tool_names:
        resolved_modalities = (EnvModality.TEXT, EnvModality.TOOL)
    else:
        resolved_modalities = (EnvModality.TEXT,)

    resolved_kinds: Sequence[WithheldKind | str]
    if withheld_kinds is not None:
        resolved_kinds = withheld_kinds
    elif held_out_entries:
        resolved_kinds = (WithheldKind.HELD_OUT_TASKS,)
    else:
        resolved_kinds = ()

    train_inputs: list[dict[str, Any]] = []
    for entry in train_entries:
        scenario = read_folder(resolved_suite, Path(entry.path).name)
        if scenario is None:
            raise PreviewValidationError(
                f"Train scenario missing scenario.json: {entry.path}"
            )
        persona_opening = (
            scenario.persona.initial_message
            if scenario.persona is not None
            else ""
        )
        instruction = (scenario.instruction or persona_opening or "").strip()
        category = split_category(scenario.use_case)
        if not category and scenario.surface_task is not None:
            category = scenario.surface_task.category
        train_inputs.append(
            {
                "id": entry.key,
                "title": _humanize_identifier(entry.key),
                "split": TRAIN,
                "instruction": instruction,
                "category": category,
                "modalities": list(resolved_modalities),
                "tools": env_tool_names,
            }
        )

    all_held_out_keys = sorted(
        historical_held_out
        | {entry.key for entry in held_out_entries}
        | {Path(entry.path).name for entry in held_out_entries}
        | {
            key.strip()
            for key in extra_held_out_keys
            if isinstance(key, str) and key.strip()
        }
    )
    extracted_answers = _extract_suite_held_out_answers(
        resolved_env, resolved_suite, held_out_entries
    )
    all_held_out_answers = tuple(
        dict.fromkeys([*extracted_answers, *extra_held_out_answers])
    )

    withheld = build_withheld_summary(
        test_tasks=len(held_out_entries),
        kinds=resolved_kinds,
        answer_exposure=answer_exposure,
    )
    return build_preview(
        train_inputs,
        withheld=withheld,
        default_modalities=resolved_modalities,
        default_tools=env_tool_names,
        held_out_keys=all_held_out_keys,
        held_out_answers=all_held_out_answers,
        min_answer_length=min_answer_length,
    )


def build_python_wheel_preview(
    tasks: Sequence[Task | Mapping[str, Any]],
    *,
    tools: Sequence[str] = (),
    per_task_tools: Mapping[str, Sequence[str]] | None = None,
    modalities: Sequence[str | EnvModality] = (EnvModality.TEXT,),
    category: str = "",
    answer_exposure: AnswerExposure | str = AnswerExposure.WITHHELD,
    withheld_kinds: Sequence[WithheldKind | str] | None = None,
    extra_held_out_keys: Sequence[str] = (),
    extra_held_out_answers: Sequence[str] = (),
    min_answer_length: int = MIN_LEAK_ANSWER_LENGTH,
) -> EnvPreview:
    """Build an allowlisted train-only preview from ``python_wheel`` tasks."""
    train_inputs: list[dict[str, Any]] = []
    held_out_keys: list[str] = [
        key.strip()
        for key in extra_held_out_keys
        if isinstance(key, str) and key.strip()
    ]
    held_out_answers: list[str] = list(extra_held_out_answers)
    held_out_count = 0

    for index, item in enumerate(tasks):
        if isinstance(item, Task):
            if not isinstance(item.id, str) or not item.id.strip():
                raise PreviewValidationError(
                    f"tasks[{index}].id must be a non-empty string"
                )
            task_id = item.id
            split_value = item.split
            instruction = item.prompt
            title = _humanize_identifier(task_id)
            task_category = category
            task_modalities: Sequence[str | EnvModality] = modalities
            private_payload: Any = item.private
            explicit_tools: Sequence[str] | None = None
        elif isinstance(item, Mapping):
            raw_id = item.get("id")
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise PreviewValidationError(
                    f"tasks[{index}].id must be a non-empty string"
                )
            task_id = raw_id
            split_value = item.get("split")
            raw_instruction = (
                item["instruction"]
                if "instruction" in item and item["instruction"] is not None
                else item.get("prompt", "")
            )
            if not isinstance(raw_instruction, str):
                raise PreviewValidationError(
                    f"tasks[{index}].instruction must be a string"
                )
            instruction = raw_instruction
            raw_title = item.get("title")
            title = (
                raw_title
                if isinstance(raw_title, str)
                else _humanize_identifier(task_id)
            )
            raw_category = item.get("category")
            task_category = (
                raw_category if isinstance(raw_category, str) else category
            )
            raw_modalities = item.get("modalities")
            task_modalities = (
                raw_modalities if raw_modalities is not None else modalities
            )
            private_payload = item.get("private")
            raw_tools = item.get("tools")
            explicit_tools = raw_tools if raw_tools is not None else None
        else:
            raise PreviewValidationError(
                f"tasks[{index}] must be a Task or mapping, got {type(item).__name__}"
            )

        if split_value != TRAIN:
            held_out_count += 1
            held_out_keys.append(task_id)
            if private_payload is not None:
                held_out_answers.extend(_iter_nested_strings(private_payload))
            continue

        if per_task_tools is not None and task_id in per_task_tools:
            resolved_tools: Sequence[str] = per_task_tools[task_id]
        elif explicit_tools is not None:
            resolved_tools = explicit_tools
        else:
            resolved_tools = tools

        train_inputs.append(
            {
                "id": task_id,
                "title": title,
                "split": TRAIN,
                "instruction": instruction,
                "category": task_category,
                "modalities": list(task_modalities),
                "tools": list(resolved_tools),
            }
        )

    if withheld_kinds is not None:
        resolved_kinds: Sequence[WithheldKind | str] = withheld_kinds
    else:
        default_kinds: list[WithheldKind] = []
        if held_out_count > 0:
            default_kinds.append(WithheldKind.HELD_OUT_TASKS)
        default_kinds.extend(
            (WithheldKind.VERIFIER_CODE, WithheldKind.REFERENCE_SOLUTIONS)
        )
        resolved_kinds = default_kinds

    withheld = build_withheld_summary(
        test_tasks=held_out_count,
        kinds=resolved_kinds,
        answer_exposure=answer_exposure,
    )
    return build_preview(
        train_inputs,
        withheld=withheld,
        default_modalities=modalities,
        default_tools=tools,
        default_category=category,
        held_out_keys=held_out_keys,
        held_out_answers=held_out_answers,
        min_answer_length=min_answer_length,
    )
