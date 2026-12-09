"""Plugin architecture, entry_points discovery, and external HTTP ASR tests."""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import numpy as np
import pytest

from app.services.live_pipeline import can_run_engine_pair_in_parallel
from engine.asr import (
    ASR_REGISTRY,
    get_all_asr_engines,
    get_asr_engine,
    register_asr_provider,
)
from engine.asr.contracts import ASRProvider, make_asr_result
from engine.asr.external_http_engine import (
    OpenAICompatibleASREngine,
    check_external_asr_availability,
)
from engine.plugins import ProviderRegistry, ProviderSpec
from engine.speaker import SPEAKER_REGISTRY, register_speaker_provider


class _DummyCustomASR:
    device = "cpu"
    initialized = True

    def is_silent(self, audio_data: np.ndarray, use_vad: bool = False) -> bool:
        return False

    def evaluate_audio_quality(self, audio_data: np.ndarray) -> dict:
        return {"quality": "excellent", "score": 100}

    async def run_asr(self, audio_data: np.ndarray, use_preprocessing: bool = True):
        return make_asr_result("plugin ok", mode="segmented")


def test_asr_runtime_plugin_registration_and_cleanup():
    spec = ProviderSpec(
        key="custom_whisper_cpp",
        metadata={
            "name": "Custom Whisper.cpp",
            "model": "ggml-large-v3",
            "description": "Custom local plugin",
            "description_en": "Custom local plugin",
            "languages": "multi",
            "languages_en": "multi",
            "supports_streaming": False,
            "supports_words": True,
            "capabilities": {"transcription": True},
        },
        factory=_DummyCustomASR,
        aliases=("whisper_cpp",),
        source="plugin",
    )
    register_asr_provider(spec)
    try:
        engine = get_asr_engine("whisper_cpp")
        assert isinstance(engine, ASRProvider)
        catalog = get_all_asr_engines()
        assert "custom_whisper_cpp" in catalog["engines"]
    finally:
        ASR_REGISTRY.unregister("custom_whisper_cpp")


def test_speaker_runtime_plugin_registration_and_cleanup():
    class _DummySpeaker:
        pass

    spec = ProviderSpec(
        key="custom_ecapa",
        metadata={"name": "Custom ECAPA", "model": "custom/ecapa", "embedding_dim": 192},
        factory=_DummySpeaker,
        aliases=("ecapa_tdnn",),
        source="plugin",
    )
    register_speaker_provider(spec)
    try:
        assert SPEAKER_REGISTRY.normalize("ecapa_tdnn", default="campplus") == "custom_ecapa"
        assert isinstance(SPEAKER_REGISTRY.create("ecapa_tdnn"), _DummySpeaker)
    finally:
        SPEAKER_REGISTRY.unregister("custom_ecapa")


def test_entry_point_discovery_isolates_broken_plugins(monkeypatch):
    def good_plugin(_registry):
        return ProviderSpec(
            key="ep_asr",
            metadata={"name": "EP ASR"},
            factory=_DummyCustomASR,
            source="entry_point",
        )

    def bad_plugin(_registry):
        raise RuntimeError("broken third-party plugin")

    fake_eps = [
        SimpleNamespace(name="good", load=lambda: good_plugin),
        SimpleNamespace(name="broken", load=lambda: bad_plugin),
    ]
    import engine.plugins as plugins_mod

    monkeypatch.setattr(
        plugins_mod.importlib.metadata,
        "entry_points",
        lambda *, group: fake_eps if group == "matrix_diarizer.asr" else [],
    )
    registry = ProviderRegistry(kind="ASR", entry_point_group="matrix_diarizer.asr")
    assert registry.contains("ep_asr")
    assert isinstance(registry.create("ep_asr"), _DummyCustomASR)


def test_external_asr_privacy_and_availability(monkeypatch):
    from engine.asr import external_http_engine

    monkeypatch.setattr(external_http_engine, "_DEFAULT_SETTINGS_REPO", None)
    monkeypatch.delenv("EXTERNAL_ASR_BASE_URL", raising=False)
    monkeypatch.delenv("EXTERNAL_ASR_ALLOW_PUBLIC", raising=False)
    status = check_external_asr_availability()
    assert status["available"] is False

    with pytest.raises(RuntimeError, match="EXTERNAL_ASR_ALLOW_PUBLIC"):
        OpenAICompatibleASREngine(base_url="https://api.openai.com/v1")

    monkeypatch.setenv("EXTERNAL_ASR_BASE_URL", "http://127.0.0.1:8080/v1")
    assert check_external_asr_availability()["available"] is True


async def test_external_openai_asr_run_asr_with_mock_transport():
    captured = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(
            200,
            json={
                "text": "你好世界",
                "language": "zh",
                "words": [
                    {"word": "你好", "start": 0.0, "end": 0.4},
                    {"word": "世界", "start": 0.4, "end": 0.9},
                ],
                "segments": [{"text": "你好世界", "start": 0.0, "end": 0.9}],
            },
        )

    engine = OpenAICompatibleASREngine(
        base_url="http://127.0.0.1:8080/v1",
        api_key="test-key",
        model="whisper-large-v3",
        allow_public=False,
        transport=httpx.MockTransport(handler),
    )
    assert isinstance(engine, ASRProvider)
    assert engine.device == "remote"
    assert can_run_engine_pair_in_parallel(engine, SimpleNamespace(device="cuda:0")) is True

    audio = np.ones(16000, dtype=np.float32) * 0.1
    result = await engine.run_asr(audio)
    assert captured["url"] == "http://127.0.0.1:8080/v1/audio/transcriptions"
    assert captured["auth"] == "Bearer test-key"
    assert result["text"] == "你好世界"
    assert result["timestamp_granularity"] == "word"
    assert result["language"] == "zh"
    assert len(result["words"] or []) == 2
    assert json.loads(json.dumps(result))["provider_metadata"]["provider"] == "external_openai"
