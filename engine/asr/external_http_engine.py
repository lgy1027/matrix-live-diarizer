"""OpenAI-compatible external HTTP ASR provider plugin."""
from __future__ import annotations

import io
import ipaddress
import os
from typing import Any
from urllib.parse import urlparse
import wave

import httpx
import numpy as np

from engine.asr.common import evaluate_audio_quality as _eval_quality
from engine.asr.common import rms_is_silent
from engine.asr.contracts import ASRResult, make_asr_result

EXTERNAL_ASR_SETTING_PREFIX = "asr.external."
_DEFAULT_SETTINGS_REPO = None


def set_external_asr_settings_repo(repo) -> None:
    """Bind the application's SettingsRepository for DB-backed External ASR config."""
    global _DEFAULT_SETTINGS_REPO
    _DEFAULT_SETTINGS_REPO = repo


def _read_settings_map(repo) -> dict[str, str]:
    if repo is None:
        return {}
    if hasattr(repo, "get_by_prefix"):
        return repo.get_by_prefix(EXTERNAL_ASR_SETTING_PREFIX)
    keys = [
        f"{EXTERNAL_ASR_SETTING_PREFIX}{k}"
        for k in ("base_url", "model", "language", "allow_public", "api_key")
    ]
    out: dict[str, str] = {}
    for k in keys:
        v = repo.get(k)
        if v is not None:
            out[k] = v
    return out


def get_external_asr_config(settings_repo=None) -> dict[str, Any]:
    """Resolve effective External ASR config (SQLite settings override .env defaults)."""
    repo = settings_repo if settings_repo is not None else _DEFAULT_SETTINGS_REPO
    values = _read_settings_map(repo)
    env_url = os.environ.get("EXTERNAL_ASR_BASE_URL", "").strip()
    env_model = os.environ.get("EXTERNAL_ASR_MODEL", "whisper-1").strip() or "whisper-1"
    env_lang = os.environ.get("EXTERNAL_ASR_LANGUAGE", "").strip()
    env_public = os.environ.get("EXTERNAL_ASR_ALLOW_PUBLIC", "").lower() in {"1", "true", "yes"}
    env_key = os.environ.get("EXTERNAL_ASR_API_KEY", "").strip()

    has_override = bool(values)
    base_url = (values.get(f"{EXTERNAL_ASR_SETTING_PREFIX}base_url") if f"{EXTERNAL_ASR_SETTING_PREFIX}base_url" in values else env_url) or ""
    model = (values.get(f"{EXTERNAL_ASR_SETTING_PREFIX}model") or env_model).strip() or "whisper-1"
    language = (values.get(f"{EXTERNAL_ASR_SETTING_PREFIX}language") if f"{EXTERNAL_ASR_SETTING_PREFIX}language" in values else env_lang) or ""
    raw_public = values.get(f"{EXTERNAL_ASR_SETTING_PREFIX}allow_public")
    allow_public = (
        raw_public.lower() in {"1", "true", "yes", "on"}
        if raw_public is not None
        else env_public
    )
    api_key = env_key
    if f"{EXTERNAL_ASR_SETTING_PREFIX}api_key" in values:
        from app.services.secret_store import decrypt_secret

        decrypted = decrypt_secret(values.get(f"{EXTERNAL_ASR_SETTING_PREFIX}api_key"))
        if decrypted:
            api_key = decrypted

    return {
        "base_url": base_url.strip(),
        "model": model,
        "language": language.strip(),
        "allow_public": allow_public,
        "api_key": api_key,
        "config_source": "settings" if has_override else "env",
    }


def _is_private_or_loopback_host(host: str) -> bool:
    lowered = host.lower().strip("[]")
    if lowered in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        ip = ipaddress.ip_address(lowered)
        return ip.is_loopback or ip.is_private or ip.is_link_local
    except ValueError:
        return False


def _validate_external_asr_url(base_url: str, *, allow_public: bool) -> str:
    cleaned = (base_url or "").strip().rstrip("/")
    if not cleaned:
        raise RuntimeError(
            "EXTERNAL_ASR_BASE_URL 未配置；请设置为 OpenAI 兼容转写服务地址"
            "（例如 http://127.0.0.1:8080/v1）。"
        )
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"非法的 EXTERNAL_ASR_BASE_URL: {base_url!r}")
    if not allow_public and not _is_private_or_loopback_host(parsed.hostname):
        raise RuntimeError(
            f"默认禁止将音频发送到公网 ASR ({parsed.hostname})；"
            "若确认外发音频，请显式设置 EXTERNAL_ASR_ALLOW_PUBLIC=true。"
        )
    return cleaned


def check_external_asr_availability(settings_repo=None) -> dict[str, Any]:
    """Check whether external OpenAI-compatible ASR is configured."""
    cfg = get_external_asr_config(settings_repo)
    base_url = cfg["base_url"]
    if not base_url:
        return {
            "available": False,
            "dependency": "EXTERNAL_ASR_BASE_URL",
            "reason": "External ASR base URL is not configured",
            "install_hint": "尚未配置外部服务地址，点击右侧“配置服务”填写后即可启用",
            "install_hint_en": "External ASR service URL is not configured. Click Configure to set it up.",
        }
    allow_public = bool(cfg["allow_public"])
    try:
        _validate_external_asr_url(base_url, allow_public=allow_public)
    except Exception as exc:
        return {
            "available": False,
            "dependency": "EXTERNAL_ASR_BASE_URL",
            "reason": str(exc),
            "install_hint": str(exc),
            "install_hint_en": str(exc),
        }
    return {"available": True}


def _encode_pcm_to_wav(audio_data: np.ndarray, sample_rate: int = 16000) -> bytes:
    samples = np.asarray(audio_data, dtype=np.float32).reshape(-1)
    clipped = np.clip(samples, -1.0, 1.0)
    int16 = (clipped * 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(int16.tobytes())
    return buf.getvalue()


class OpenAICompatibleASREngine:
    """Adapter for external OpenAI `/v1/audio/transcriptions` compatible servers."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        language: str | None = None,
        timeout_sec: float | None = None,
        allow_public: bool | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        cfg = get_external_asr_config()
        if allow_public is None:
            allow_public = bool(cfg["allow_public"])
        raw_url = base_url if base_url is not None else cfg["base_url"]
        self.base_url = _validate_external_asr_url(raw_url, allow_public=allow_public)
        self.api_key = (
            api_key if api_key is not None else cfg["api_key"]
        ).strip()
        self.model = (
            model if model is not None else cfg["model"]
        ).strip() or "whisper-1"
        self.language = (
            language if language is not None else cfg["language"]
        ).strip() or None
        raw_timeout = (
            timeout_sec
            if timeout_sec is not None
            else float(os.environ.get("EXTERNAL_ASR_TIMEOUT_SEC", "60") or 60)
        )
        self.timeout_sec = max(1.0, float(raw_timeout))
        self.device = "remote"
        self.initialized = True
        self._transport = transport

    def is_silent(self, audio_data: np.ndarray, use_vad: bool = False) -> bool:
        return rms_is_silent(audio_data)

    def evaluate_audio_quality(self, audio_data: np.ndarray) -> dict[str, Any]:
        return _eval_quality(audio_data)

    async def run_asr(
        self, audio_data: np.ndarray, use_preprocessing: bool = True
    ) -> ASRResult:
        if audio_data is None or len(audio_data) == 0 or self.is_silent(audio_data):
            return make_asr_result("", mode="segmented")

        wav_bytes = _encode_pcm_to_wav(audio_data)
        endpoint = (
            self.base_url
            if self.base_url.endswith("/audio/transcriptions")
            else f"{self.base_url}/audio/transcriptions"
        )
        headers: dict[str, str] = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        form_data: dict[str, Any] = {
            "model": self.model,
            "response_format": "verbose_json",
            "timestamp_granularities[]": ["word", "segment"],
        }
        if self.language:
            form_data["language"] = self.language
        try:
            from app.services.hotwords import format_hotwords_for_prompt, resolve_effective_hotwords

            hotwords = resolve_effective_hotwords()
            if hotwords:
                form_data["prompt"] = format_hotwords_for_prompt(hotwords[:50])
        except Exception:
            pass

        async with httpx.AsyncClient(
            timeout=self.timeout_sec,
            follow_redirects=False,
            transport=self._transport,
        ) as client:
            response = await client.post(
                endpoint,
                headers=headers,
                data=form_data,
                files={"file": ("audio.wav", wav_bytes, "audio/wav")},
            )
        response.raise_for_status()
        payload = response.json()
        return self._normalize_payload(payload)

    def _normalize_payload(self, payload: dict[str, Any]) -> ASRResult:
        text = str(payload.get("text") or "").strip()
        language = payload.get("language")
        raw_words = payload.get("words") or []
        words = [
            {
                "text": str(item.get("word") or item.get("text") or ""),
                "start": float(item.get("start", 0.0)),
                "end": float(item.get("end", item.get("start", 0.0))),
            }
            for item in raw_words
            if isinstance(item, dict) and str(item.get("word") or item.get("text") or "")
        ]
        raw_segments = payload.get("segments") or []
        segments = [
            {
                "text": str(seg.get("text") or "").strip(),
                "start": float(seg.get("start", 0.0)),
                "end": float(seg.get("end", seg.get("start", 0.0))),
                "speaker": seg.get("speaker"),
                "words": None,
            }
            for seg in raw_segments
            if isinstance(seg, dict) and str(seg.get("text") or "").strip()
        ]
        return make_asr_result(
            text,
            words=words or None,
            segments=segments or None,
            language=str(language) if language else self.language,
            provider_metadata={"provider": "external_openai", "model": self.model},
            mode="segmented",
            is_final=True,
        )
