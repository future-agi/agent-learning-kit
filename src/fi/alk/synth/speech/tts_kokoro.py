"""Optional SDK-only offline Kokoro-82M ONNX TTS backend (NEVER baked into E2B).

Driven directly via ``onnxruntime`` (Apache-2.0 weights + misaki Apache-2.0 lexicons) with
ZERO GPL/LGPL dependencies (no ``espeak-ng``, no ``phonemizer``, no ``kokoro``/``kokoro-onnx``
pip wrappers). Any word absent from the Apache-2.0 lexicon raises :class:`OutOfLexiconError`
so the speech factory's rejection-sampling loop resamples deterministically.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import tempfile
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from .tts_base import (
    OutOfLexiconError,
    TtsBackend,
    TtsUnavailableError,
    default_synth_cache_root,
    partition_voices,
)

KOKORO_SAMPLE_RATE = 24_000
KOKORO_MAX_PHONEME_TOKENS = 510
_WORD_OR_PUNCT_RE = re.compile(r"[A-Za-z]+(?:'[A-Za-z]+)?|[.,!?;:\-—()\"]")

# Standard Kokoro-82M v1.0 IPA token vocabulary (matches upstream config.json).
_KOKORO_SYMBOLS = (
    ";:,.!?¡¿—…\"«»“” "
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    "ɑɐɒæɓʙβɔɕçɗɖðʤəɘɚɛɜɝɞɟʄɡɠɢʛɦɧħɥʜɨɪʝɭɬɫɮʟɱɯɰŋɳɲɴøɵɸθœɶʘɹɺɾɻʀʁɽʂʃʈʧʉʊʋⱱʌɣɤʍχʎʏʑʐʒʔʡʕʢǀǁǂǃ"
    "ˈˌːˑʼʴʰʱʲʷˠˤ˞↓↑→↗↘'̩'ᵻ"
)
KOKORO_VOCAB: dict[str, int] = {ch: idx + 1 for idx, ch in enumerate(_KOKORO_SYMBOLS)}

_KOKORO_US_VOICES: tuple[str, ...] = (
    "af_heart",
    "af_bella",
    "af_nicole",
    "af_sarah",
    "af_sky",
    "af_nova",
    "am_adam",
    "am_michael",
    "am_fenrir",
    "am_liam",
    "am_onyx",
    "am_echo",
)

_KOKORO_GB_VOICES: tuple[str, ...] = (
    "bf_emma",
    "bf_isabella",
    "bf_alice",
    "bf_lily",
    "bm_george",
    "bm_lewis",
    "bm_daniel",
    "bm_fable",
)


@dataclass(frozen=True)
class KokoroAssetSpec:
    """Pinned offline Kokoro/misaki asset specification."""

    filename: str
    url: str
    sha256: str
    license_spdx: str = "Apache-2.0"


# Official Apache-2.0 Kokoro-82M int8 ONNX + voices + misaki en lexicons.
# Pinned SHA-256 digests are verified during ``fetch_kokoro_models()``.
KOKORO_ASSET_MANIFEST: tuple[KokoroAssetSpec, ...] = (
    KokoroAssetSpec(
        filename="kokoro-v1.0.int8.onnx",
        url="https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.int8.onnx",
        sha256="6e7425610820554308843f2679e4369a4b7396e6786b97493f28d5283d46d799",
    ),
    KokoroAssetSpec(
        filename="voices-v1.0.bin",
        url="https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin",
        sha256="bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d",
    ),
    KokoroAssetSpec(
        filename="us_gold.json",
        url="https://raw.githubusercontent.com/hexgrad/misaki/v0.9.4/misaki/data/us_gold.json",
        sha256="5a68f251b74348b0a173e62688e1d7c4c9d52e7ef2ec0d8db6882d76e9347bb1",
    ),
    KokoroAssetSpec(
        filename="us_silver.json",
        url="https://raw.githubusercontent.com/hexgrad/misaki/v0.9.4/misaki/data/us_silver.json",
        sha256="844ef7f5bb36019096446218999352bf43393e1b4f3a8ff21f380237d2d45a1e",
    ),
    KokoroAssetSpec(
        filename="gb_gold.json",
        url="https://raw.githubusercontent.com/hexgrad/misaki/v0.9.4/misaki/data/gb_gold.json",
        sha256="d3d2809b385c74cf302c3d79d2fb0768a014d9f4821662c3c09d93a1be0f32e7",
    ),
    KokoroAssetSpec(
        filename="gb_silver.json",
        url="https://raw.githubusercontent.com/hexgrad/misaki/v0.9.4/misaki/data/gb_silver.json",
        sha256="2b4a5e449031523f68e504558148d726045df3a43b5a7d79d33e231f49788b76",
    ),
)


def default_kokoro_cache_dir(cache_dir: str | Path | None = None) -> Path:
    """Resolve the local Kokoro asset cache directory."""
    if cache_dir is not None:
        p = Path(cache_dir).expanduser()
        return p if p.name == "kokoro" else p / "kokoro"
    return default_synth_cache_root() / "kokoro"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _default_download(url: str, timeout_s: float = 120.0) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "agent-learning-kit/synth-fetch-models"},
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return resp.read()


def fetch_kokoro_models(
    cache_dir: str | Path | None = None,
    *,
    manifest: tuple[KokoroAssetSpec, ...] = KOKORO_ASSET_MANIFEST,
    downloader: Callable[[str], bytes] | None = None,
    verify_sha256: bool = True,
) -> dict[str, Path]:
    """Download Kokoro-82M int8 ONNX, voices, and Apache-2.0 misaki lexicons with SHA-256 verification."""
    target_dir = default_kokoro_cache_dir(cache_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    fetch_fn = downloader if downloader is not None else _default_download
    paths: dict[str, Path] = {}

    for asset in manifest:
        dst = target_dir / asset.filename
        if dst.is_file():
            if not verify_sha256 or _sha256_file(dst) == asset.sha256:
                paths[asset.filename] = dst
                continue

        raw = fetch_fn(asset.url)
        actual_sha = _sha256_bytes(raw)
        if verify_sha256 and actual_sha != asset.sha256:
            raise ValueError(
                f"SHA-256 mismatch for {asset.filename}: "
                f"expected {asset.sha256}, got {actual_sha}"
            )

        fd, tmp_name = tempfile.mkstemp(prefix=".kokoro-", suffix=".tmp", dir=str(target_dir))
        try:
            with os.fdopen(fd, "wb") as fp:
                fp.write(raw)
            os.replace(tmp_name, dst)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        paths[asset.filename] = dst

    return paths


def _extract_phoneme_entry(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, Mapping):
        default = value.get("DEFAULT")
        if isinstance(default, str) and default.strip():
            return default.strip()
        for v in value.values():
            if isinstance(v, str) and v.strip():
                return v.strip()
    return None


def _find_unmatched_tokens(text: str, matches: list[re.Match[str]]) -> list[str]:
    """Return any non-whitespace tokens containing characters not matched by ``_WORD_OR_PUNCT_RE``."""
    unmatched: list[str] = []
    seen: set[str] = set()
    pos = 0
    n = len(text)

    def _record_gap(start: int, end: int) -> None:
        idx = start
        while idx < end:
            if text[idx].isspace():
                idx += 1
                continue
            tok_start = idx
            while tok_start > 0 and not text[tok_start - 1].isspace():
                tok_start -= 1
            tok_end = idx + 1
            while tok_end < n and not text[tok_end].isspace():
                tok_end += 1
            tok = text[tok_start:tok_end]
            if tok not in seen:
                seen.add(tok)
                unmatched.append(tok)
            idx = max(idx + 1, tok_end)

    for match in matches:
        if match.start() > pos:
            _record_gap(pos, match.start())
        pos = match.end()
    if pos < n:
        _record_gap(pos, n)
    return unmatched


def lexicon_g2p(
    text: str,
    *,
    gold_lexicon: Mapping[str, Any],
    silver_lexicon: Mapping[str, Any] | None = None,
    max_tokens: int | None = KOKORO_MAX_PHONEME_TOKENS,
) -> str:
    """Convert English text to IPA phonemes strictly via Apache-2.0 misaki lexicons.

    Raises :class:`OutOfLexiconError` if:
    * Any non-whitespace character falls outside the ASCII word/punctuation tokenizer
      (e.g. Devanagari, accented letters, CJK, digits, or symbols);
    * Any word token is missing from both lexicons; or
    * The resulting phoneme sequence exceeds Kokoro's ``max_tokens`` (510) limit.

    Zero espeak-ng or phonemizer fallback is ever invoked.
    """
    matches = list(_WORD_OR_PUNCT_RE.finditer(text))
    unmatched = _find_unmatched_tokens(text, matches)
    if unmatched:
        raise OutOfLexiconError(unmatched)
    if not matches:
        return ""
    silver = silver_lexicon or {}
    missing: list[str] = []
    pieces: list[str] = []

    for match in matches:
        tok = match.group(0)
        if not tok[0].isalpha():
            pieces.append(tok)
            continue
        phonemes = (
            _extract_phoneme_entry(gold_lexicon.get(tok))
            or _extract_phoneme_entry(gold_lexicon.get(tok.lower()))
            or _extract_phoneme_entry(silver.get(tok))
            or _extract_phoneme_entry(silver.get(tok.lower()))
        )
        if phonemes is None:
            missing.append(tok)
        else:
            pieces.append(phonemes)

    if missing:
        raise OutOfLexiconError(missing)
    joined = " ".join(pieces)
    if max_tokens is not None:
        token_count = sum(1 for ch in joined if ch in KOKORO_VOCAB)
        if token_count > max_tokens:
            raise OutOfLexiconError(
                [f"<sequence_too_long:{token_count}_tokens_exceeds_{max_tokens}>"]
            )
    return joined


def encode_kokoro_tokens(
    phonemes: str,
    *,
    max_len: int = KOKORO_MAX_PHONEME_TOKENS,
) -> np.ndarray:
    """Encode an IPA phoneme string into padded Kokoro token IDs ``[0, *ids, 0]``.

    Raises :class:`OutOfLexiconError` when the token sequence exceeds ``max_len``
    rather than silently truncating spoken output.
    """
    ids = [KOKORO_VOCAB[ch] for ch in phonemes if ch in KOKORO_VOCAB]
    if len(ids) > max_len:
        raise OutOfLexiconError(
            [f"<sequence_too_long:{len(ids)}_tokens_exceeds_{max_len}>"]
        )
    return np.asarray([[0, *ids, 0]], dtype=np.int64)


class KokoroOnnxBackend(TtsBackend):
    """Optional SDK-only offline Kokoro-82M int8 ONNX TTS backend."""

    name = "kokoro_onnx"
    license_spdx = "Apache-2.0"
    is_cloud = False
    deterministic = True
    supported_languages = ("en", "en-us", "en-gb", "en_us", "en_gb")

    def __init__(
        self,
        *,
        cache_dir: str | Path | None = None,
        speed: float = 1.0,
        manifest: tuple[KokoroAssetSpec, ...] = KOKORO_ASSET_MANIFEST,
        verify_sha256: bool = True,
    ) -> None:
        self.asset_dir = default_kokoro_cache_dir(cache_dir)
        self.speed = float(speed)
        self.model = "kokoro-v1.0.int8"
        self.sample_rate = KOKORO_SAMPLE_RATE
        self._manifest = manifest
        self._expected_sha256: dict[str, str] = {
            spec.filename: spec.sha256 for spec in manifest if spec.sha256
        }
        self._verify_sha256 = bool(verify_sha256)
        self._session: Any = None
        self._voices_table: dict[str, np.ndarray] | None = None
        self._lexicons: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}

    def _verify_asset_sha256(self, path: Path) -> None:
        if not self._verify_sha256:
            return
        expected = self._expected_sha256.get(path.name)
        if not expected:
            return
        actual = _sha256_file(path)
        if actual != expected:
            raise ValueError(
                f"Kokoro asset SHA-256 mismatch for {path.name} at {path}: "
                f"expected {expected}, got {actual}"
            )

    def _required_files(self) -> tuple[Path, ...]:
        return (
            self.asset_dir / "kokoro-v1.0.int8.onnx",
            self.asset_dir / "voices-v1.0.bin",
            self.asset_dir / "us_gold.json",
            self.asset_dir / "us_silver.json",
        )

    def is_available(self) -> bool:
        """Return True iff ``onnxruntime`` is importable and required local assets exist."""
        if importlib.util.find_spec("onnxruntime") is None:
            return False
        return all(p.is_file() for p in self._required_files())

    def voices(self, lang: str = "en", split: str = "train") -> list[str]:
        norm = lang.strip().lower().replace("_", "-")
        if norm.startswith("en-gb"):
            return partition_voices(_KOKORO_GB_VOICES, split)
        if norm.startswith("en-us"):
            return partition_voices(_KOKORO_US_VOICES, split)
        if norm.startswith("en"):
            # Partition US and GB rosters independently so en / en-us / en-gb never cross splits.
            return partition_voices(_KOKORO_US_VOICES, split) + partition_voices(
                _KOKORO_GB_VOICES, split
            )
        return []

    def _load_lexicon(self, lang: str) -> tuple[dict[str, Any], dict[str, Any]]:
        accent = "gb" if lang.strip().lower().replace("_", "-").startswith("en-gb") else "us"
        if accent in self._lexicons:
            return self._lexicons[accent]
        gold_path = self.asset_dir / f"{accent}_gold.json"
        silver_path = self.asset_dir / f"{accent}_silver.json"
        if not gold_path.is_file():
            gold_path = self.asset_dir / "us_gold.json"
            silver_path = self.asset_dir / "us_silver.json"
        if not gold_path.is_file():
            raise TtsUnavailableError(
                f"Kokoro lexicon file missing at {gold_path}. "
                "Fetch assets via `fi.alk.synth.speech.fetch_kokoro_models()`."
            )
        self._verify_asset_sha256(gold_path)
        gold = json.loads(gold_path.read_text(encoding="utf-8"))
        if silver_path.is_file():
            self._verify_asset_sha256(silver_path)
            silver = json.loads(silver_path.read_text(encoding="utf-8"))
        else:
            silver = {}
        self._lexicons[accent] = (gold, silver)
        return gold, silver

    def _load_voices(self) -> dict[str, np.ndarray]:
        if self._voices_table is not None:
            return self._voices_table
        voices_path = self.asset_dir / "voices-v1.0.bin"
        if not voices_path.is_file():
            raise TtsUnavailableError(
                f"Kokoro voices archive missing at {voices_path}. "
                "Fetch assets via `fi.alk.synth.speech.fetch_kokoro_models()`."
            )
        self._verify_asset_sha256(voices_path)
        loaded = np.load(voices_path, allow_pickle=False)
        table: dict[str, np.ndarray] = {}
        try:
            for key in loaded.files:
                table[str(key)] = np.asarray(loaded[key], dtype=np.float32)
        finally:
            loaded.close()
        self._voices_table = table
        return table

    def _load_session(self) -> Any:
        if self._session is not None:
            return self._session
        if importlib.util.find_spec("onnxruntime") is None:
            raise TtsUnavailableError(
                "onnxruntime is not installed. Install `onnxruntime` for offline Kokoro TTS."
            )
        model_path = self.asset_dir / "kokoro-v1.0.int8.onnx"
        if not model_path.is_file():
            raise TtsUnavailableError(
                f"Kokoro ONNX model missing at {model_path}. "
                "Fetch assets via `fi.alk.synth.speech.fetch_kokoro_models()`."
            )
        self._verify_asset_sha256(model_path)
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        self._session = ort.InferenceSession(
            str(model_path),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        return self._session

    def synthesize(
        self,
        text: str,
        voice: str,
        *,
        lang: str = "en-US",
        seed: int = 0,
    ) -> tuple[np.ndarray, int]:
        _ = seed
        gold, silver = self._load_lexicon(lang)
        phonemes = lexicon_g2p(text, gold_lexicon=gold, silver_lexicon=silver)
        tokens = encode_kokoro_tokens(phonemes)
        n_phoneme_tokens = max(0, tokens.shape[1] - 2)

        voices_table = self._load_voices()
        if voice not in voices_table:
            raise TtsUnavailableError(
                f"Voice {voice!r} not found in {self.asset_dir / 'voices-v1.0.bin'}"
            )
        voice_bank = voices_table[voice]
        style_idx = min(n_phoneme_tokens, voice_bank.shape[0] - 1)
        style = voice_bank[style_idx].reshape(1, -1).astype(np.float32, copy=False)

        session = self._load_session()
        input_names = {inp.name for inp in session.get_inputs()}
        token_key = "input_ids" if "input_ids" in input_names else "tokens"
        feeds: dict[str, Any] = {
            token_key: tokens,
            "style": style,
            "speed": np.asarray([self.speed], dtype=np.float32),
        }
        outputs = session.run(None, feeds)
        audio = np.asarray(outputs[0], dtype=np.float32).reshape(-1)
        return np.clip(audio, -1.0, 1.0).astype(np.float32, copy=False), KOKORO_SAMPLE_RATE


__all__ = [
    "KOKORO_ASSET_MANIFEST",
    "KOKORO_MAX_PHONEME_TOKENS",
    "KOKORO_SAMPLE_RATE",
    "KOKORO_VOCAB",
    "KokoroAssetSpec",
    "KokoroOnnxBackend",
    "default_kokoro_cache_dir",
    "encode_kokoro_tokens",
    "fetch_kokoro_models",
    "lexicon_g2p",
]
