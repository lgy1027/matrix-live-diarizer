"""Tests for OpenAI-compatible external HTTP ASR provider."""
import asyncio
import json

import httpx
import numpy as np
import pytest

from engine.asr.external_http_engine import (
    OpenAICompatibleASREngine as ExternalHttpAsrEngine,
    get_external_asr_config,
    set_external_asr_settings_repo,
)


def test_external_http_asr_rejects_public_url_without_opt_in():
    with pytest.raises(RuntimeError):
        ExternalHttpAsrEngine(base_url="https://api.example.com/v1", allow_public=False)


def test_external_http_asr_transcribes_with_mock_transport():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(
            200,
            json={
                "text": "hello world",
                "language": "en",
                "words": [
                    {"word": "hello", "start": 0.0, "end": 0.4},
                    {"word": "world", "start": 0.4, "end": 0.9},
                ],
                "segments": [
                    {"text": "hello world", "start": 0.0, "end": 0.9, "speaker": "S0"}
                ],
            },
        )

    engine = ExternalHttpAsrEngine(
        base_url="http://127.0.0.1:8081/v1",
        api_key="sk-local",
        model="whisper-1",
        language="en",
        transport=httpx.MockTransport(handler),
    )
    sr = 16000
    audio = (np.sin(2 * np.pi * 220 * np.arange(sr) / sr) * 0.2).astype(np.float32)
    result = asyncio.run(engine.run_asr(audio))
    assert captured["url"] == "http://127.0.0.1:8081/v1/audio/transcriptions"
    assert captured["auth"] == "Bearer sk-local"
    assert result["text"] == "hello world"
    assert result["timestamp_granularity"] == "word"
    assert len(result["words"]) == 2
    assert len(result["segments"]) == 1


def test_external_http_asr_silence_returns_empty():
    engine = ExternalHttpAsrEngine(base_url="http://127.0.0.1:8081/v1")
    silent = np.zeros(16000, dtype=np.float32)
    result = asyncio.run(engine.run_asr(silent))
    assert result["text"] == ""


def test_external_http_asr_reads_settings_repo_override():
    class FakeRepo:
        def get_by_prefix(self, prefix):
            return {
                f"{prefix}base_url": "http://127.0.0.1:9090/v1",
                f"{prefix}model": "custom-asr",
                f"{prefix}allow_public": "true",
            }

    try:
        set_external_asr_settings_repo(FakeRepo())
        cfg = get_external_asr_config()
        assert cfg["base_url"] == "http://127.0.0.1:9090/v1"
        assert cfg["model"] == "custom-asr"
        assert cfg["allow_public"] is True
        assert cfg["config_source"] == "settings"
    finally:
        set_external_asr_settings_repo(None)


def test_external_asr_settings_api_endpoints(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_pkg
    from app.config import config
    from app.repositories.settings import SettingsRepository

    monkeypatch.setenv("STORAGE_DB_PATH", str(tmp_path / "ext_asr.db"))
    monkeypatch.setenv("DEPLOYMENT_MODE", "local")
    monkeypatch.setattr(config.deployment, "mode", "local")
    monkeypatch.setattr(config.server, "host", "127.0.0.1")
    monkeypatch.setenv("LLM_MOCK", "true")
    monkeypatch.setenv("TEST_AUTH_BYPASS", "1")
    application = app_pkg.create_app()
    client = TestClient(application)

    r_get = client.get("/v1/asr/external/settings")
    assert r_get.status_code == 200

    r_put = client.put(
        "/v1/asr/external/settings",
        json={
            "base_url": "http://127.0.0.1:8081/v1",
            "model": "whisper-large-v3",
            "language": "zh",
            "api_key": "sk-secret",
            "allow_public": False,
        },
    )
    assert r_put.status_code == 200
    body = r_put.json()
    assert body["base_url"] == "http://127.0.0.1:8081/v1"
    assert body["has_api_key"] is True
    assert SettingsRepository(application.state.db).get("asr.external.base_url") == "http://127.0.0.1:8081/v1"

    r_clear = client.put(
        "/v1/asr/external/settings",
        json={"base_url": "", "clear_api_key": True},
    )
    assert r_clear.status_code == 200
    assert r_clear.json()["has_api_key"] is False

    from engine.asr.external_http_engine import set_external_asr_settings_repo

    set_external_asr_settings_repo(None)
