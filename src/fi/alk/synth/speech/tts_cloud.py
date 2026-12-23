"""Cloud TTS backends (Vertex, Gemini, Cartesia, OpenAI) for hosted synthetic ASR generation.

Per Founder Decisions #1 & #5:
* Primary hosted speech path uses Vertex/Gemini TTS + Cartesia (zero models baked in Docker).
* OpenAI TTS is supported as an additional BYO cloud option.
* ElevenLabs is strictly excluded via :func:`check_tts_provider_allowed`.
* Every cloud backend supports injectable ``http_transport`` for deterministic offline testing
  and :class:`TtsDiskCache` for 100% reproducible reseals without re-calling APIs.
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from ...media import parse_wav_mono_float32
from .tts_base import (
    TtsBackend,
    TtsDiskCache,
    TtsError,
    TtsUnavailableError,
    partition_voices,
    resolve_tts_backend,
)

CLOUD_TTS_SAMPLE_RATE = 24_000
_RATE_RE = re.compile(r"rate=(\d+)", re.IGNORECASE)


@dataclass(frozen=True)
class HttpResponse:
    """Minimal HTTP response returned by an injectable or default transport."""

    status_code: int
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)


HttpTransport = Callable[
    [str, str, Mapping[str, str], bytes | None, float],
    HttpResponse,
]


def default_http_transport(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes | None,
    timeout_s: float,
) -> HttpResponse:
    """Stdlib ``urllib.request`` HTTP transport with clean status and error propagation."""
    req = urllib.request.Request(
        url=url,
        data=body,
        headers=dict(headers),
        method=method.upper(),
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return HttpResponse(
                status_code=int(resp.status),
                body=resp.read(),
                headers=resp_headers,
            )
    except urllib.error.HTTPError as exc:
        err_body = exc.read() if exc.fp is not None else b""
        err_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        return HttpResponse(
            status_code=int(exc.code),
            body=err_body,
            headers=err_headers,
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise TtsError(f"HTTP transport error for {url}: {exc}") from exc


def _decode_pcm16_or_wav(raw: bytes, *, default_sr: int = CLOUD_TTS_SAMPLE_RATE) -> tuple[np.ndarray, int]:
    if not raw:
        raise TtsError("TTS API returned empty audio payload")
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        samples, sr, _frames = parse_wav_mono_float32(raw)
        return np.clip(samples, -1.0, 1.0).astype(np.float32, copy=False), int(sr)
    if len(raw) % 2 != 0:
        raise TtsError(f"Invalid PCM16 audio byte length {len(raw)} (must be even)")
    pcm16 = np.frombuffer(raw, dtype="<i2")
    samples = (pcm16.astype(np.float32) / 32768.0).astype(np.float32, copy=False)
    return np.clip(samples, -1.0, 1.0).astype(np.float32, copy=False), int(default_sr)


def _decode_pcm_f32_or_wav(raw: bytes, *, default_sr: int = CLOUD_TTS_SAMPLE_RATE) -> tuple[np.ndarray, int]:
    if not raw:
        raise TtsError("TTS API returned empty audio payload")
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        samples, sr, _frames = parse_wav_mono_float32(raw)
        return np.clip(samples, -1.0, 1.0).astype(np.float32, copy=False), int(sr)
    if len(raw) % 4 != 0:
        raise TtsError(f"Invalid PCM f32le audio byte length {len(raw)} (must be a multiple of 4)")
    samples = np.frombuffer(raw, dtype="<f4").astype(np.float32, copy=True)
    if not np.all(np.isfinite(samples)):
        raise TtsError("TTS API returned non-finite float32 audio samples")
    return np.clip(samples, -1.0, 1.0).astype(np.float32, copy=False), int(default_sr)


def _normalize_bcp47(lang: str) -> str:
    cleaned = str(lang or "en-US").strip().replace("_", "-")
    low = cleaned.lower()
    mapping = {
        "en": "en-US",
        "en-us": "en-US",
        "en-gb": "en-GB",
        "en-in": "en-IN",
        "hi": "hi-IN",
        "hi-in": "hi-IN",
        "hinglish": "en-IN",
        "es": "es-ES",
        "es-es": "es-ES",
        "fr": "fr-FR",
        "fr-fr": "fr-FR",
        "de": "de-DE",
        "de-de": "de-DE",
        "ja": "ja-JP",
        "ja-jp": "ja-JP",
        "ta": "ta-IN",
        "ta-in": "ta-IN",
        "bn": "bn-IN",
        "bn-in": "bn-IN",
        "te": "te-IN",
        "te-in": "te-IN",
        "kn": "kn-IN",
        "kn-in": "kn-IN",
    }
    return mapping.get(low, cleaned or "en-US")


# Script-aware voice gating: native Indic scripts vs Latin.
# Standard regional voices (ta-IN, bn-IN, te-IN, kn-IN) produce garbled output on Latin text.
_INDIC_SCRIPT_RANGES: tuple[tuple[str, int, int], ...] = (
    ("Deva", 0x0900, 0x097F),  # Devanagari (Hindi)
    ("Beng", 0x0980, 0x09FF),  # Bengali
    ("Taml", 0x0B80, 0x0BFF),  # Tamil
    ("Telu", 0x0C00, 0x0C7F),  # Telugu
    ("Knda", 0x0C80, 0x0CFF),  # Kannada
)
_STRICT_NATIVE_SCRIPT_FOR_LOCALE: dict[str, str] = {
    "ta-IN": "Taml",
    "bn-IN": "Beng",
    "te-IN": "Telu",
    "kn-IN": "Knda",
}
_LOCALE_FOR_INDIC_SCRIPT: dict[str, str] = {
    "Deva": "hi-IN",
    "Taml": "ta-IN",
    "Beng": "bn-IN",
    "Telu": "te-IN",
    "Knda": "kn-IN",
}


def detect_text_script(text: str) -> str:
    """Detect dominant script of ``text``: ``Deva``, ``Taml``, ``Beng``, ``Telu``, ``Knda``, or ``Latn``."""
    counts: dict[str, int] = {}
    latin_count = 0
    for ch in str(text or ""):
        cp = ord(ch)
        matched = False
        for code, lo, hi in _INDIC_SCRIPT_RANGES:
            if lo <= cp <= hi:
                counts[code] = counts.get(code, 0) + 1
                matched = True
                break
        if not matched and ("a" <= ch.lower() <= "z"):
            latin_count += 1
    if counts:
        top_script, top_n = max(counts.items(), key=lambda kv: kv[1])
        # Return native Indic script whenever meaningful native characters are present
        if top_n >= 2 or (top_n >= 1 and latin_count == 0):
            return top_script
    return "Latn"


def resolve_script_gated_lang(text: str, lang: str) -> str:
    """Gate target TTS locale by the actual script of ``text``.

    NEVER sends Latin text to ``ta-IN``, ``bn-IN``, ``te-IN``, or ``kn-IN`` Standard voices —
    routes Latin-script text for those regional locales to ``en-IN`` instead.
    """
    bcp = _normalize_bcp47(lang)
    script = detect_text_script(text)
    required_script = _STRICT_NATIVE_SCRIPT_FOR_LOCALE.get(bcp)
    if required_script is not None and script != required_script:
        if script in _LOCALE_FOR_INDIC_SCRIPT:
            return _LOCALE_FOR_INDIC_SCRIPT[script]
        return "en-IN"
    if script in _LOCALE_FOR_INDIC_SCRIPT and bcp.startswith("en"):
        return _LOCALE_FOR_INDIC_SCRIPT[script]
    return bcp


def select_script_gated_voice(
    backend: TtsBackend,
    text: str,
    *,
    lang: str = "en",
    split: str = "train",
    seed: int = 0,
) -> tuple[str, str]:
    """Select ``(voice_id, effective_lang)`` gated by ``text`` script."""
    eff_lang = resolve_script_gated_lang(text, lang)
    voice_id = backend.select_voice(lang=eff_lang, split=split, seed=seed)
    return voice_id, eff_lang


def _normalize_iso2(lang: str) -> str:
    bcp = _normalize_bcp47(lang)
    return bcp.split("-", 1)[0].lower()


def _parse_rate_from_mime(mime_type: str, default_sr: int = CLOUD_TTS_SAMPLE_RATE) -> int:
    match = _RATE_RE.search(mime_type or "")
    if match:
        val = int(match.group(1))
        if val > 0:
            return val
    return default_sr


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _exchange_service_account_token(
    sa_path: Path,
    *,
    transport: HttpTransport,
    timeout_s: float,
) -> str:
    """Exchange a Google Service Account JSON file for an OAuth2 Bearer token."""
    raw_info = json.loads(sa_path.read_text(encoding="utf-8"))
    client_email = str(raw_info.get("client_email") or "").strip()
    private_key_pem = str(raw_info.get("private_key") or "").strip()
    token_uri = str(raw_info.get("token_uri") or "https://oauth2.googleapis.com/token").strip()
    if not client_email or not private_key_pem:
        raise TtsUnavailableError(
            f"Service account file {sa_path} is missing client_email or private_key"
        )

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    now = int(time.time())
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    claim = _b64url(
        json.dumps(
            {
                "iss": client_email,
                "scope": "https://www.googleapis.com/auth/cloud-platform",
                "aud": token_uri,
                "iat": now,
                "exp": now + 3600,
            },
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header}.{claim}".encode("ascii")
    key = serialization.load_pem_private_key(private_key_pem.encode("utf-8"), password=None)
    signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())  # type: ignore[union-attr]
    assertion = f"{header}.{claim}.{_b64url(signature)}"

    form_body = urllib.parse.urlencode(
        {
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": assertion,
        }
    ).encode("utf-8")
    resp = transport(
        "POST",
        token_uri,
        {"Content-Type": "application/x-www-form-urlencoded"},
        form_body,
        timeout_s,
    )
    if resp.status_code != 200:
        raise TtsUnavailableError(
            f"Google OAuth token exchange failed with HTTP {resp.status_code}: "
            f"{resp.body[:200].decode('utf-8', errors='replace')}"
        )
    parsed = json.loads(resp.body.decode("utf-8"))
    token = str(parsed.get("access_token") or "").strip()
    if not token:
        raise TtsUnavailableError("Google OAuth token response did not include access_token")
    return token


class _BaseCloudTtsBackend(TtsBackend):
    """Shared retry, transport injection, and disk-cache logic for cloud TTS providers."""

    is_cloud = True
    deterministic = False

    def __init__(
        self,
        *,
        http_transport: HttpTransport | None = None,
        cache: TtsDiskCache | None = None,
        cache_dir: str | Path | None = None,
        timeout_s: float = 30.0,
        max_retries: int = 3,
        retry_backoff_s: float = 0.5,
    ) -> None:
        self._transport: HttpTransport = (
            http_transport if http_transport is not None else default_http_transport
        )
        if cache is not None:
            self._cache: TtsDiskCache | None = cache
        elif cache_dir is not None:
            self._cache = TtsDiskCache(cache_dir)
        else:
            self._cache = None
        self.timeout_s = float(timeout_s)
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_s = max(0.0, float(retry_backoff_s))

    def _send_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
    ) -> HttpResponse:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers = {"Content-Type": "application/json", **headers}

        last_resp: HttpResponse | None = None
        for attempt in range(self.max_retries + 1):
            resp = self._transport("POST", url, req_headers, body, self.timeout_s)
            if resp.status_code < 400:
                return resp
            last_resp = resp
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                if self.retry_backoff_s > 0.0:
                    time.sleep(self.retry_backoff_s * (2**attempt))
                continue
            break

        assert last_resp is not None
        snippet = last_resp.body[:300].decode("utf-8", errors="replace")
        if last_resp.status_code in (401, 403):
            raise TtsUnavailableError(
                f"{self.name} TTS authentication failed (HTTP {last_resp.status_code}): {snippet}"
            )
        raise TtsError(
            f"{self.name} TTS request failed (HTTP {last_resp.status_code}): {snippet}"
        )

    def _synthesize_uncached(
        self,
        text: str,
        voice: str,
        *,
        lang: str,
        seed: int,
    ) -> tuple[np.ndarray, int]:
        raise NotImplementedError

    def synthesize(
        self,
        text: str,
        voice: str,
        *,
        lang: str = "en",
        seed: int = 0,
    ) -> tuple[np.ndarray, int]:
        params = self.cache_params()
        if self._cache is not None:
            cached = self._cache.get(
                self.name,
                voice,
                lang,
                text,
                model=params["model"],
                sample_rate=params["sample_rate"],
                speed=params["speed"],
            )
            if cached is not None:
                return cached
        pcm, sr = self._synthesize_uncached(text, voice, lang=lang, seed=seed)
        if self._cache is not None:
            self._cache.put(
                self.name,
                voice,
                lang,
                text,
                pcm,
                sr,
                model=params["model"],
                cache_sample_rate=params["sample_rate"],
                speed=params["speed"],
            )
            roundtripped = self._cache.get(
                self.name,
                voice,
                lang,
                text,
                model=params["model"],
                sample_rate=params["sample_rate"],
                speed=params["speed"],
            )
            if roundtripped is not None:
                return roundtripped
        return pcm, sr


# ---------------------------------------------------------------------------
# 1. Vertex / Google Cloud Text-to-Speech
# ---------------------------------------------------------------------------

_VERTEX_VOICES_BY_LANG: dict[str, tuple[str, ...]] = {
    "en-US": (
        "en-US-Chirp3-HD-Aoede",
        "en-US-Chirp3-HD-Charon",
        "en-US-Chirp3-HD-Fenrir",
        "en-US-Chirp3-HD-Kore",
        "en-US-Chirp3-HD-Leda",
        "en-US-Chirp3-HD-Orus",
        "en-US-Neural2-C",
        "en-US-Neural2-D",
        "en-US-Neural2-F",
        "en-US-Neural2-J",
    ),
    "en-GB": (
        "en-GB-Neural2-A",
        "en-GB-Neural2-B",
        "en-GB-Neural2-C",
        "en-GB-Neural2-D",
    ),
    "en-IN": (
        "en-IN-Chirp3-HD-Aoede",
        "en-IN-Chirp3-HD-Kore",
        "en-IN-Neural2-A",
        "en-IN-Neural2-B",
        "en-IN-Neural2-C",
        "en-IN-Neural2-D",
    ),
    "hi-IN": (
        "hi-IN-Chirp3-HD-Aoede",
        "hi-IN-Chirp3-HD-Kore",
        "hi-IN-Neural2-A",
        "hi-IN-Neural2-B",
        "hi-IN-Neural2-C",
        "hi-IN-Neural2-D",
    ),
    "es-ES": ("es-ES-Neural2-A", "es-ES-Neural2-B", "es-ES-Neural2-C", "es-ES-Neural2-F"),
    "fr-FR": ("fr-FR-Neural2-A", "fr-FR-Neural2-B", "fr-FR-Neural2-C", "fr-FR-Neural2-D"),
    "de-DE": ("de-DE-Neural2-A", "de-DE-Neural2-B", "de-DE-Neural2-C", "de-DE-Neural2-F"),
    "ja-JP": ("ja-JP-Neural2-B", "ja-JP-Neural2-C", "ja-JP-Neural2-D"),
    "ta-IN": ("ta-IN-Standard-A", "ta-IN-Standard-B", "ta-IN-Standard-C", "ta-IN-Standard-D"),
    "bn-IN": ("bn-IN-Standard-A", "bn-IN-Standard-B", "bn-IN-Standard-C", "bn-IN-Standard-D"),
    "te-IN": ("te-IN-Standard-A", "te-IN-Standard-B"),
    "kn-IN": ("kn-IN-Standard-A", "kn-IN-Standard-B", "kn-IN-Standard-C", "kn-IN-Standard-D"),
}


class VertexTtsBackend(_BaseCloudTtsBackend):
    """Google Cloud Text-to-Speech / Vertex AI TTS backend requesting LINEAR16 24 kHz PCM."""

    name = "vertex"
    license_spdx = "LicenseRef-Google-Cloud-TTS"
    supported_languages = (
        "en",
        "en-US",
        "en-GB",
        "en-IN",
        "hi",
        "hi-IN",
        "hinglish",
        "es-ES",
        "fr-FR",
        "de-DE",
        "ja-JP",
        "ta-IN",
        "bn-IN",
        "te-IN",
        "kn-IN",
    )

    def __init__(
        self,
        *,
        access_token: str | None = None,
        api_key: str | None = None,
        credentials_path: str | Path | None = None,
        project_id: str | None = None,
        endpoint: str | None = None,
        sample_rate: int = CLOUD_TTS_SAMPLE_RATE,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._explicit_access_token = access_token
        self._explicit_api_key = api_key
        self._credentials_path = Path(credentials_path).expanduser() if credentials_path else None
        self._project_id = project_id
        self.endpoint = (
            endpoint
            or os.environ.get("VERTEX_TTS_ENDPOINT", "").strip()
            or "https://texttospeech.googleapis.com/v1/text:synthesize"
        )
        self.sample_rate = int(sample_rate)
        self._cached_sa_token: tuple[str, float] | None = None

    def _creds_file(self) -> Path | None:
        if self._credentials_path is not None:
            return self._credentials_path if self._credentials_path.is_file() else None
        env_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
        if env_path:
            p = Path(env_path).expanduser()
            if p.is_file():
                return p
        return None

    def _resolve_bearer_token(self) -> str | None:
        if self._explicit_access_token and self._explicit_access_token.strip():
            return self._explicit_access_token.strip()
        for var in ("VERTEX_TTS_ACCESS_TOKEN", "GOOGLE_CLOUD_TTS_ACCESS_TOKEN"):
            val = os.environ.get(var, "").strip()
            if val:
                return val
        return None

    def _bearer_token_from_env(self) -> str | None:
        return self._resolve_bearer_token()

    def _api_key_from_env(self) -> str | None:
        if self._explicit_api_key and self._explicit_api_key.strip():
            return self._explicit_api_key.strip()
        val = os.environ.get("GOOGLE_CLOUD_TTS_API_KEY", "").strip()
        return val or None

    def is_available(self) -> bool:
        return bool(
            self._resolve_bearer_token()
            or self._api_key_from_env()
            or self._creds_file() is not None
        )

    def _resolve_auth_headers(self) -> dict[str, str]:
        token = self._resolve_bearer_token()
        if token:
            headers = {"Authorization": f"Bearer {token}"}
        else:
            api_key = self._api_key_from_env()
            if api_key:
                headers = {"x-goog-api-key": api_key}
            else:
                sa_path = self._creds_file()
                if sa_path is None:
                    raise TtsUnavailableError(
                        "Vertex TTS credentials not configured. Set VERTEX_TTS_ACCESS_TOKEN, "
                        "GOOGLE_CLOUD_TTS_API_KEY, or GOOGLE_APPLICATION_CREDENTIALS."
                    )
                now = time.time()
                if self._cached_sa_token is not None and now < self._cached_sa_token[1]:
                    sa_token = self._cached_sa_token[0]
                else:
                    sa_token = _exchange_service_account_token(
                        sa_path,
                        transport=self._transport,
                        timeout_s=self.timeout_s,
                    )
                    self._cached_sa_token = (sa_token, now + 3000.0)
                headers = {"Authorization": f"Bearer {sa_token}"}

        project = (
            self._project_id
            or os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
            or os.environ.get("VERTEX_PROJECT_ID", "").strip()
        )
        if project:
            headers["x-goog-user-project"] = project
        return headers

    def voices(self, lang: str = "en", split: str = "train") -> list[str]:
        bcp = _normalize_bcp47(lang)
        roster = _VERTEX_VOICES_BY_LANG.get(bcp) or _VERTEX_VOICES_BY_LANG["en-US"]
        return partition_voices(roster, split)

    def select_voice_for_text(
        self,
        text: str,
        *,
        lang: str = "en",
        split: str = "train",
        seed: int = 0,
    ) -> str:
        """Select a Vertex voice gated by ``text`` script (never sends Latin to ta/bn/te/kn-IN)."""
        eff_lang = resolve_script_gated_lang(text, lang)
        return self.select_voice(lang=eff_lang, split=split, seed=seed)

    def _synthesize_uncached(
        self,
        text: str,
        voice: str,
        *,
        lang: str,
        seed: int,
    ) -> tuple[np.ndarray, int]:
        bcp = resolve_script_gated_lang(text, lang)
        # If the caller supplied a Google voice name like "ta-IN-Standard-A" for Latin text,
        # strictly gate it to an en-IN regional voice so Standard Indic voices never receive Latin.
        voice_parts = voice.split("-")
        voice_lang = f"{voice_parts[0]}-{voice_parts[1]}" if len(voice_parts) >= 2 else bcp
        req_script = _STRICT_NATIVE_SCRIPT_FOR_LOCALE.get(voice_lang)
        if req_script is not None and detect_text_script(text) != req_script:
            voice = self.select_voice(lang="en-IN", split="train", seed=seed)
            voice_lang = "en-IN"
        payload = {
            "input": {"text": text},
            "voice": {"languageCode": voice_lang, "name": voice},
            "audioConfig": {
                "audioEncoding": "LINEAR16",
                "sampleRateHertz": self.sample_rate,
            },
        }
        headers = self._resolve_auth_headers()
        resp = self._send_json(self.endpoint, headers=headers, payload=payload)
        try:
            data = json.loads(resp.body.decode("utf-8"))
        except ValueError as exc:
            raise TtsError("Vertex TTS returned invalid JSON response") from exc
        b64_audio = data.get("audioContent")
        if not isinstance(b64_audio, str) or not b64_audio.strip():
            raise TtsError("Vertex TTS response missing 'audioContent'")
        raw = base64.b64decode(b64_audio)
        return _decode_pcm16_or_wav(raw, default_sr=self.sample_rate)


# ---------------------------------------------------------------------------
# 2. Gemini Audio / TTS API
# ---------------------------------------------------------------------------

_GEMINI_VOICES: tuple[str, ...] = (
    "Kore",
    "Puck",
    "Charon",
    "Fenrir",
    "Aoede",
    "Leda",
    "Orus",
    "Zephyr",
    "Sulafat",
    "Achird",
    "Algenib",
    "Algieba",
)


class GeminiTtsBackend(_BaseCloudTtsBackend):
    """Gemini native Audio/TTS backend supporting English, Hindi (hi-IN), and multilingual voices."""

    name = "gemini"
    license_spdx = "LicenseRef-Google-Gemini-API"
    supported_languages = (
        "en",
        "en-US",
        "en-GB",
        "en-IN",
        "hi",
        "hi-IN",
        "hinglish",
        "es",
        "fr",
        "de",
        "ja",
    )

    def __init__(
        self,
        *,
        api_key: str | None = None,
        access_token: str | None = None,
        project_id: str | None = None,
        location: str = "us-central1",
        model: str | None = None,
        endpoint: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._explicit_api_key = api_key
        self._explicit_access_token = access_token
        self._project_id = project_id
        self._location = location
        self.model = (
            model
            or os.environ.get("GEMINI_TTS_MODEL", "").strip()
            or "gemini-2.5-flash-preview-tts"
        )
        self.sample_rate = CLOUD_TTS_SAMPLE_RATE
        self._endpoint_override = endpoint

    def _resolve_api_key(self) -> str | None:
        if self._explicit_api_key:
            return self._explicit_api_key.strip()
        for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
            val = os.environ.get(var, "").strip()
            if val:
                return val
        return None

    def is_available(self) -> bool:
        return bool(self._resolve_api_key() or (self._explicit_access_token and self._project_id))

    def _resolve_url_and_headers(self) -> tuple[str, dict[str, str]]:
        api_key = self._resolve_api_key()
        if api_key:
            url = (
                self._endpoint_override
                or f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
            )
            return url, {"x-goog-api-key": api_key}

        if self._explicit_access_token and self._project_id:
            url = (
                self._endpoint_override
                or f"https://{self._location}-aiplatform.googleapis.com/v1/projects/"
                f"{self._project_id}/locations/{self._location}/publishers/google/"
                f"models/{self.model}:generateContent"
            )
            return url, {"Authorization": f"Bearer {self._explicit_access_token.strip()}"}

        raise TtsUnavailableError(
            "Gemini TTS credentials not configured. Set GEMINI_API_KEY or GOOGLE_API_KEY "
            "(or pass access_token + project_id for Vertex Gemini)."
        )

    def voices(self, lang: str = "en", split: str = "train") -> list[str]:
        _ = lang
        return partition_voices(_GEMINI_VOICES, split)

    def _synthesize_uncached(
        self,
        text: str,
        voice: str,
        *,
        lang: str,
        seed: int,
    ) -> tuple[np.ndarray, int]:
        _ = (lang, seed)
        url, headers = self._resolve_url_and_headers()
        payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": text}],
                }
            ],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {
                            "voiceName": voice,
                        }
                    }
                },
            },
        }
        resp = self._send_json(url, headers=headers, payload=payload)
        try:
            body = json.loads(resp.body.decode("utf-8"))
        except ValueError as exc:
            raise TtsError("Gemini TTS returned invalid JSON response") from exc

        inline_data: Mapping[str, Any] | None = None
        for cand in body.get("candidates") or []:
            content = cand.get("content") or {}
            for part in content.get("parts") or []:
                candidate_inline = part.get("inlineData") or part.get("inline_data")
                if isinstance(candidate_inline, Mapping) and candidate_inline.get("data"):
                    inline_data = candidate_inline
                    break
            if inline_data is not None:
                break

        if inline_data is None:
            raise TtsError("Gemini TTS response missing inline audio data")

        b64_data = str(inline_data["data"])
        mime_type = str(inline_data.get("mimeType") or inline_data.get("mime_type") or "")
        sr = _parse_rate_from_mime(mime_type, default_sr=CLOUD_TTS_SAMPLE_RATE)
        raw = base64.b64decode(b64_data)
        return _decode_pcm16_or_wav(raw, default_sr=sr)


# ---------------------------------------------------------------------------
# 3. Cartesia Sonic TTS API
# ---------------------------------------------------------------------------

_CARTESIA_VOICES_BY_LANG: dict[str, tuple[str, ...]] = {
    "en": (
        "a0e99841-438c-4a64-b679-ae501e7d6091",
        "79a125e8-cd45-4c13-8a67-188112f4dd22",
        "694f9389-aac1-45b6-b726-9d9369183238",
        "b7d50908-b17c-442d-ad8d-810c63997ed9",
        "c2ac25f9-ecc4-4f56-9095-651354df60c0",
        "41534e16-2966-4c6b-9670-111411def906",
        "87748186-23bb-4158-a1eb-332911b0b708",
        "95856005-0332-41b0-935f-352e296aa0df",
    ),
    "hi": (
        "3b554273-4299-48b9-9aaf-eefd438e3941",
        "28ca2041-5dda-42df-8123-f58ea9c3da00",
        "bec003e2-3cb3-429c-8468-206a393c67ad",
        "faf0731e-dfb9-4cfc-8119-259a79b27e12",
    ),
}


class CartesiaTtsBackend(_BaseCloudTtsBackend):
    """Cartesia Sonic API backend requesting raw 24 kHz ``pcm_f32le`` audio bytes."""

    name = "cartesia"
    license_spdx = "LicenseRef-Cartesia-API"
    supported_languages = ("en", "en-US", "en-GB", "en-IN", "hi", "hi-IN", "hinglish", "es", "fr", "de", "ja")

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model_id: str = "sonic-2",
        api_version: str = "2025-04-16",
        endpoint: str = "https://api.cartesia.ai/tts/bytes",
        sample_rate: int = CLOUD_TTS_SAMPLE_RATE,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._explicit_api_key = api_key
        self.model_id = model_id
        self.api_version = api_version
        self.endpoint = endpoint
        self.sample_rate = int(sample_rate)

    def _resolve_api_key(self) -> str | None:
        if self._explicit_api_key:
            return self._explicit_api_key.strip()
        val = os.environ.get("CARTESIA_API_KEY", "").strip()
        return val or None

    def is_available(self) -> bool:
        return self._resolve_api_key() is not None

    def voices(self, lang: str = "en", split: str = "train") -> list[str]:
        iso2 = _normalize_iso2(lang)
        roster = _CARTESIA_VOICES_BY_LANG.get(iso2) or _CARTESIA_VOICES_BY_LANG["en"]
        return partition_voices(roster, split)

    def _synthesize_uncached(
        self,
        text: str,
        voice: str,
        *,
        lang: str,
        seed: int,
    ) -> tuple[np.ndarray, int]:
        _ = seed
        api_key = self._resolve_api_key()
        if not api_key:
            raise TtsUnavailableError(
                "Cartesia TTS credentials not configured. Set CARTESIA_API_KEY."
            )
        iso2 = _normalize_iso2(lang)
        headers = {
            "X-API-Key": api_key,
            "Cartesia-Version": self.api_version,
        }
        payload = {
            "model_id": self.model_id,
            "transcript": text,
            "voice": {"mode": "id", "id": voice},
            "language": iso2,
            "output_format": {
                "container": "raw",
                "encoding": "pcm_f32le",
                "sample_rate": self.sample_rate,
            },
        }
        resp = self._send_json(self.endpoint, headers=headers, payload=payload)
        return _decode_pcm_f32_or_wav(resp.body, default_sr=self.sample_rate)


# ---------------------------------------------------------------------------
# 4. OpenAI Speech API
# ---------------------------------------------------------------------------

_OPENAI_VOICES: tuple[str, ...] = (
    "alloy",
    "ash",
    "ballad",
    "coral",
    "echo",
    "fable",
    "nova",
    "onyx",
    "sage",
    "shimmer",
    "verse",
)


class OpenAiTtsBackend(_BaseCloudTtsBackend):
    """OpenAI ``/v1/audio/speech`` TTS backend requesting 24 kHz PCM16 audio."""

    name = "openai"
    license_spdx = "LicenseRef-OpenAI-API"
    supported_languages = ("en", "en-US", "en-GB", "en-IN", "hi", "hi-IN", "hinglish", "es", "fr", "de", "ja")

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str = "gpt-4o-mini-tts",
        base_url: str | None = None,
        sample_rate: int = CLOUD_TTS_SAMPLE_RATE,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._explicit_api_key = api_key
        self.model = model
        resolved_base = (
            base_url
            or os.environ.get("OPENAI_BASE_URL", "").strip()
            or "https://api.openai.com/v1"
        ).rstrip("/")
        self.endpoint = f"{resolved_base}/audio/speech"
        self.sample_rate = int(sample_rate)

    def _resolve_api_key(self) -> str | None:
        if self._explicit_api_key:
            return self._explicit_api_key.strip()
        val = os.environ.get("OPENAI_API_KEY", "").strip()
        return val or None

    def is_available(self) -> bool:
        return self._resolve_api_key() is not None

    def voices(self, lang: str = "en", split: str = "train") -> list[str]:
        _ = lang
        return partition_voices(_OPENAI_VOICES, split)

    def _synthesize_uncached(
        self,
        text: str,
        voice: str,
        *,
        lang: str,
        seed: int,
    ) -> tuple[np.ndarray, int]:
        _ = (lang, seed)
        api_key = self._resolve_api_key()
        if not api_key:
            raise TtsUnavailableError(
                "OpenAI TTS credentials not configured. Set OPENAI_API_KEY."
            )
        headers = {"Authorization": f"Bearer {api_key}"}
        payload = {
            "model": self.model,
            "input": text,
            "voice": voice,
            "response_format": "pcm",
        }
        resp = self._send_json(self.endpoint, headers=headers, payload=payload)
        return _decode_pcm16_or_wav(resp.body, default_sr=self.sample_rate)


__all__ = [
    "CLOUD_TTS_SAMPLE_RATE",
    "CartesiaTtsBackend",
    "GeminiTtsBackend",
    "HttpResponse",
    "HttpTransport",
    "OpenAiTtsBackend",
    "VertexTtsBackend",
    "default_http_transport",
    "detect_text_script",
    "resolve_script_gated_lang",
    "resolve_tts_backend",
    "select_script_gated_voice",
]
