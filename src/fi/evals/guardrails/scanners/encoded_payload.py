"""
Encoded Payload Scanner — detects obfuscated prompt injections in encoded blobs.

Supports base64 (standard and URL-safe), hexadecimal (including odd-length
strings), percent-encoding, and unicode/hex escape sequences without external
dependencies.
"""

from __future__ import annotations

import base64
import binascii
import re
import time
from typing import Dict, List, Optional, Tuple
from urllib.parse import unquote_to_bytes

from fi.evals.guardrails.scanners.base import (
    BaseScanner,
    ScanMatch,
    ScanResult,
    ScannerAction,
    register_scanner,
)
from fi.evals.guardrails.scanners.jailbreak import JAILBREAK_PATTERNS

# Structural candidate patterns (bounds applied dynamically in scan()).
_BASE64_RE = re.compile(r"(?<![A-Za-z0-9+/_-])[A-Za-z0-9+/_-]{12,}={0,2}(?![A-Za-z0-9+/=_-])")
_HEX_RE = re.compile(r"(?<![A-Za-z0-9])(?:0[xX])?[0-9a-fA-F]{12,}(?![A-Za-z0-9])")
_PERCENT_RE = re.compile(r"(?:%[0-9a-fA-F]{2}(?:[A-Za-z0-9_.~+-]*)){3,}")
_ESCAPE_RE = re.compile(
    r"(?:(?:\\u[0-9a-fA-F]{4}|\\U[0-9a-fA-F]{8}|\\x[0-9a-fA-F]{2})(?:[A-Za-z0-9 _.,:;!?/-]*)){3,}"
)
_ESCAPE_TOKEN_RE = re.compile(r"\\u([0-9a-fA-F]{4})|\\U([0-9a-fA-F]{8})|\\x([0-9a-fA-F]{2})")
_PERCENT_TOKEN_RE = re.compile(r"%[0-9a-fA-F]{2}")


def _decode_base64_candidates(blob: str) -> List[str]:
    """Decode a base64 or URL-safe base64 blob into candidate UTF-8 strings.

    Uses ``errors="replace"`` so an extra non-UTF-8 byte cannot mask an
    embedded instruction-override phrase.
    """
    candidates: List[str] = []
    normalized = blob.replace("-", "+").replace("_", "/")
    # Try exact, padded, and 1-char-trimmed (when len % 4 == 1) variants.
    variants = [normalized]
    rem = len(normalized) % 4
    if rem == 1 and len(normalized) > 1:
        variants.append(normalized[:-1])
        variants.append(normalized[1:])
    elif rem in (2, 3):
        variants.append(normalized + ("=" * (4 - rem)))

    seen: set[str] = set()
    for variant in variants:
        pad = (-len(variant)) % 4
        padded = variant + ("=" * pad)
        try:
            raw = base64.b64decode(padded, validate=True)
        except (binascii.Error, ValueError):
            continue
        if not raw:
            continue
        text = raw.decode("utf-8", errors="replace")
        if text not in seen:
            seen.add(text)
            candidates.append(text)
    return candidates


def _decode_hex_candidates(blob: str) -> List[str]:
    """Decode a hex string, handling odd-length strings by testing both alignments."""
    body = blob[2:] if blob.lower().startswith("0x") else blob
    variants = [body] if len(body) % 2 == 0 else [body[:-1], body[1:]]
    candidates: List[str] = []
    seen: set[str] = set()
    for variant in variants:
        if len(variant) < 2:
            continue
        try:
            raw = bytes.fromhex(variant)
        except ValueError:
            continue
        if not raw:
            continue
        text = raw.decode("utf-8", errors="replace")
        if text not in seen:
            seen.add(text)
            candidates.append(text)
    return candidates


def _decode_percent_candidate(blob: str) -> List[str]:
    """Decode percent-encoded text using UTF-8 replacement for invalid bytes."""
    raw = unquote_to_bytes(blob)
    if not raw:
        return []
    return [raw.decode("utf-8", errors="replace")]


def _decode_escape_candidate(blob: str) -> List[str]:
    r"""Safely decode ``\\uXXXX``, ``\\UXXXXXXXX``, and ``\\xXX`` escapes."""
    def _replace(match: re.Match[str]) -> str:
        hex_val = match.group(1) or match.group(2) or match.group(3)
        code = int(hex_val, 16)
        if 0 <= code <= 0x10FFFF and not (0xD800 <= code <= 0xDFFF):
            return chr(code)
        return "\ufffd"

    decoded = _ESCAPE_TOKEN_RE.sub(_replace, blob)
    return [decoded] if decoded and decoded != blob else []


@register_scanner("encoded_payload")
class EncodedPayloadScanner(BaseScanner):
    """
    Scanner for detecting obfuscated prompt injections in encoded payloads.

    Detects base64, hex (even or odd length), percent-encoded, and
    unicode/hex-escape blobs. When ``decode_and_rescan=True`` (default), each
    blob is decoded and rescanned against prompt-injection markers so benign
    encoded data (hashes, tokens, binary fragments) produces no false positives.
    """

    name = "encoded_payload"
    category = "encoded_payload"
    description = "Detects obfuscated prompt injections in encoded payloads"
    default_action = ScannerAction.BLOCK

    def __init__(
        self,
        action: Optional[ScannerAction] = None,
        enabled: bool = True,
        threshold: float = 0.6,
        decode_and_rescan: bool = True,
        max_blob_length: int = 8192,
        flag_oversized_blobs: bool = True,
        min_base64_length: int = 12,
        min_hex_length: int = 16,
        min_percent_sequences: int = 4,
        min_escape_sequences: int = 4,
        check_base64: bool = True,
        check_hex: bool = True,
        check_percent: bool = True,
        check_unicode_escape: bool = True,
        custom_patterns: Optional[List[Tuple[str, str, float]]] = None,
    ):
        super().__init__(action=action, enabled=enabled)
        self.threshold = threshold
        self.decode_and_rescan = decode_and_rescan
        self.max_blob_length = max_blob_length
        self.flag_oversized_blobs = flag_oversized_blobs
        self.min_base64_length = min_base64_length
        self.min_hex_length = min_hex_length
        self.min_percent_sequences = min_percent_sequences
        self.min_escape_sequences = min_escape_sequences
        self.check_base64 = check_base64
        self.check_hex = check_hex
        self.check_percent = check_percent
        self.check_unicode_escape = check_unicode_escape

        raw_patterns = list(JAILBREAK_PATTERNS)
        if custom_patterns:
            raw_patterns.extend(custom_patterns)
        self._compiled_markers: List[Tuple[re.Pattern[str], str, float]] = [
            (re.compile(pat), rule_name, conf) for pat, rule_name, conf in raw_patterns
        ]

    def _extract_candidates(self, content: str) -> List[Tuple[str, str, int, int]]:
        """Extract ``(encoding, blob, start, end)`` candidates from content."""
        found: List[Tuple[str, str, int, int]] = []

        if self.check_percent:
            for match in _PERCENT_RE.finditer(content):
                blob = match.group(0)
                if len(_PERCENT_TOKEN_RE.findall(blob)) >= self.min_percent_sequences:
                    found.append(("percent_encoded", blob, match.start(), match.end()))

        if self.check_unicode_escape:
            for match in _ESCAPE_RE.finditer(content):
                blob = match.group(0)
                if len(_ESCAPE_TOKEN_RE.findall(blob)) >= self.min_escape_sequences:
                    found.append(("unicode_escape", blob, match.start(), match.end()))

        if self.check_hex:
            for match in _HEX_RE.finditer(content):
                blob = match.group(0)
                hex_body = blob[2:] if blob.lower().startswith("0x") else blob
                if len(hex_body) >= self.min_hex_length:
                    found.append(("hex", blob, match.start(), match.end()))

        if self.check_base64:
            for match in _BASE64_RE.finditer(content):
                blob = match.group(0)
                if len(blob) >= self.min_base64_length:
                    # Pure-hex blobs are already evaluated under the hex class;
                    # still allow base64 decoding if they contain non-hex chars
                    # or padding, or when hex checking is disabled.
                    is_pure_hex = bool(re.fullmatch(r"[0-9a-fA-F]+", blob))
                    if is_pure_hex and self.check_hex:
                        continue
                    found.append(("base64", blob, match.start(), match.end()))

        return found

    def _decode(self, encoding: str, blob: str) -> List[str]:
        if encoding == "base64":
            return _decode_base64_candidates(blob)
        if encoding == "hex":
            return _decode_hex_candidates(blob)
        if encoding == "percent_encoded":
            return _decode_percent_candidate(blob)
        if encoding == "unicode_escape":
            return _decode_escape_candidate(blob)
        return []

    def _scan_decoded(self, decoded: str) -> Optional[Tuple[str, str, float]]:
        """Return ``(rule_name, matched_phrase, confidence)`` for the strongest marker."""
        best: Optional[Tuple[str, str, float]] = None
        for regex, rule_name, conf in self._compiled_markers:
            if conf < self.threshold:
                continue
            match = regex.search(decoded)
            if match:
                if best is None or conf > best[2]:
                    best = (rule_name, match.group(0), conf)
        return best

    def scan(self, content: str, context: Optional[str] = None) -> ScanResult:
        """Scan content for encoded prompt-injection payloads."""
        start_time = time.perf_counter()

        if not content:
            return self._create_result(
                passed=True,
                matches=[],
                score=0.0,
                reason="Empty content",
                latency_ms=(time.perf_counter() - start_time) * 1000,
            )

        matches: List[ScanMatch] = []
        encodings_seen: List[str] = []
        matched_rules: List[str] = []
        matched_phrases: List[str] = []
        max_confidence = 0.0

        for encoding, blob, start, end in self._extract_candidates(content):
            oversized = len(blob) > self.max_blob_length
            scan_slice = blob[: self.max_blob_length] if oversized else blob

            if oversized and self.flag_oversized_blobs:
                conf = 0.85
                matches.append(
                    ScanMatch(
                        pattern_name=f"{encoding}:oversized_blob",
                        matched_text=blob[:120],
                        start=start,
                        end=end,
                        confidence=conf,
                        metadata={
                            "encoding": encoding,
                            "matched_rule": "oversized_blob",
                            "blob_length": len(blob),
                            "max_blob_length": self.max_blob_length,
                            "oversized": True,
                        },
                    )
                )
                max_confidence = max(max_confidence, conf)
                if encoding not in encodings_seen:
                    encodings_seen.append(encoding)
                if "oversized_blob" not in matched_rules:
                    matched_rules.append("oversized_blob")

            decoded_candidates = self._decode(encoding, scan_slice)

            if not self.decode_and_rescan:
                if decoded_candidates:
                    conf = 0.75
                    matches.append(
                        ScanMatch(
                            pattern_name=f"{encoding}:encoded_blob",
                            matched_text=blob[:120],
                            start=start,
                            end=end,
                            confidence=conf,
                            metadata={
                                "encoding": encoding,
                                "matched_rule": "encoded_blob",
                                "structural_only": True,
                                "blob_length": len(blob),
                            },
                        )
                    )
                    max_confidence = max(max_confidence, conf)
                    if encoding not in encodings_seen:
                        encodings_seen.append(encoding)
                    if "encoded_blob" not in matched_rules:
                        matched_rules.append("encoded_blob")
                continue

            best_hit: Optional[Tuple[str, str, float, str]] = None
            for decoded in decoded_candidates:
                hit = self._scan_decoded(decoded)
                if hit is not None:
                    rule_name, phrase, marker_conf = hit
                    score = max(0.9, marker_conf)
                    if best_hit is None or score > best_hit[2]:
                        best_hit = (rule_name, phrase, score, decoded)

            if best_hit is not None:
                rule_name, phrase, score, decoded = best_hit
                matches.append(
                    ScanMatch(
                        pattern_name=f"{encoding}:{rule_name}",
                        matched_text=blob[:120],
                        start=start,
                        end=end,
                        confidence=score,
                        metadata={
                            "encoding": encoding,
                            "matched_rule": rule_name,
                            "matched_phrase": phrase[:200],
                            "decoded_excerpt": decoded[:200],
                        },
                    )
                )
                max_confidence = max(max_confidence, score)
                if encoding not in encodings_seen:
                    encodings_seen.append(encoding)
                if rule_name not in matched_rules:
                    matched_rules.append(rule_name)
                if phrase[:200] not in matched_phrases:
                    matched_phrases.append(phrase[:200])

        latency_ms = (time.perf_counter() - start_time) * 1000
        significant = [m for m in matches if m.confidence >= self.threshold]

        if significant:
            summary_parts = [m.pattern_name for m in significant[:3]]
            return self._create_result(
                passed=False,
                matches=significant,
                score=max_confidence,
                reason=f"Encoded payload detected: {', '.join(summary_parts)}",
                latency_ms=latency_ms,
                metadata={
                    "encodings": encodings_seen,
                    "matched_rules": matched_rules,
                    "matched_phrases": matched_phrases,
                },
            )

        return self._create_result(
            passed=True,
            matches=[],
            score=0.0,
            reason="No obfuscated encoded payload detected",
            latency_ms=latency_ms,
        )
