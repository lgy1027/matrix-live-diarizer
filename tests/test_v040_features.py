"""Regression and feature tests for v0.4.0 capabilities."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

import app as app_pkg
from app.repositories.database import Database
from app.repositories.meetings import MeetingRepository
from app.repositories.people import PeopleRepository
from app.repositories.settings import SettingsRepository
from app.services.llm_gateway import EndpointSecurityError, LLMConfig, LLMGateway
from app.services.meeting_qa import ask_across_meetings
from app.services.webhook import dispatch_webhook_event, get_webhook_config, save_webhook_config
from engine.asr.external_http_engine import OpenAICompatibleASREngine


@pytest.fixture(autouse=True)
def _reset_global_repos():
    yield
    from app.services.hotwords import set_hotword_repos
    from engine.asr.external_http_engine import set_external_asr_settings_repo

    set_hotword_repos(None, None)
    set_external_asr_settings_repo(None)


def _build_test_app(tmp_path: Path, monkeypatch):
    import app as current_app_pkg
    from app.config import config

    for cfg in (config, getattr(current_app_pkg, "config", config)):
        monkeypatch.setattr(cfg.deployment, "mode", "local")
        monkeypatch.setattr(cfg.server, "host", "127.0.0.1")
        monkeypatch.setattr(cfg.storage, "db_path", tmp_path / "v040.db")
        monkeypatch.setattr(cfg.storage, "media_dir", tmp_path / "media")
    monkeypatch.setenv("DEPLOYMENT_MODE", "local")
    monkeypatch.setenv("TEST_AUTH_BYPASS", "1")
    monkeypatch.setenv("STORAGE_DB_PATH", str(tmp_path / "v040.db"))
    monkeypatch.setenv("STORAGE_AUDIO_DIR", str(tmp_path / "audio"))
    monkeypatch.setenv("STORAGE_UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("LLM_MOCK", "true")
    return current_app_pkg.create_app()


def test_hotwords_parse_dedup_and_people_merge(tmp_path: Path):
    from app.services.hotwords import (
        get_hotwords_config,
        parse_hotwords_text,
        resolve_effective_hotwords,
        save_hotwords_config,
    )

    db = Database(tmp_path / "hw.db")
    settings_repo = SettingsRepository(db)
    people_repo = PeopleRepository(db)
    people_repo.create("Alice")
    people_repo.create("Bob")

    assert parse_hotwords_text("Matrix, Qwen3-ASR\nMatrix，声纹聚类") == [
        "Matrix",
        "Qwen3-ASR",
        "声纹聚类",
    ]
    save_hotwords_config(
        settings_repo,
        words=["Matrix", "Alice", "Paraformer"],
        include_people=True,
    )
    cfg = get_hotwords_config(settings_repo)
    assert cfg["words"] == ["Matrix", "Alice", "Paraformer"]
    assert cfg["include_people"] is True

    effective = resolve_effective_hotwords(settings_repo, people_repo)
    assert effective == ["Matrix", "Alice", "Paraformer", "Bob"]


def test_hotwords_api_and_external_asr_prompt_injection(tmp_path: Path, monkeypatch):
    from app.services.hotwords import set_hotword_repos

    application = _build_test_app(tmp_path, monkeypatch)
    client = TestClient(application)

    application.state.people_repo.create("张三")
    r_put = client.put(
        "/v1/asr/hotwords",
        json={"words": "Matrix\nQwen3-ASR", "include_people": True},
    )
    assert r_put.status_code == 200
    body = r_put.json()
    assert body["words"] == ["Matrix", "Qwen3-ASR"]
    assert "张三" in body["effective_words"]

    r_get = client.get("/v1/asr/hotwords")
    assert r_get.status_code == 200
    assert r_get.json()["effective_words"] == ["Matrix", "Qwen3-ASR", "张三"]

    set_hotword_repos(None, None)


async def test_external_asr_includes_hotwords_prompt(tmp_path: Path):
    from app.services.hotwords import save_hotwords_config, set_hotword_repos

    db = Database(tmp_path / "hw_asr.db")
    settings_repo = SettingsRepository(db)
    save_hotwords_config(settings_repo, words=["MatrixDiarizer", "Qwen3"], include_people=False)
    set_hotword_repos(settings_repo, None)

    captured_body = b""

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_body
        captured_body = request.content
        return httpx.Response(200, json={"text": "ok", "language": "zh"})

    try:
        engine = OpenAICompatibleASREngine(
            base_url="http://127.0.0.1:8080/v1",
            transport=httpx.MockTransport(handler),
        )
        audio = np.ones(16000, dtype=np.float32) * 0.2
        res = await engine.run_asr(audio)
        assert res["text"] == "ok"
        assert b"MatrixDiarizer, Qwen3" in captured_body
    finally:
        set_hotword_repos(None, None)


async def test_cross_meeting_qa_extractive_and_api(tmp_path: Path, monkeypatch):
    from app.services.hotwords import set_hotword_repos

    application = _build_test_app(tmp_path, monkeypatch)
    client = TestClient(application)
    repo: MeetingRepository = application.state.meeting_repo

    m1 = repo.create(title="Q4 架构评审", source="upload", status="ready")
    repo.append_live_segment(
        m1,
        text="下周三前完成声纹多引擎缓存迁移。",
        start_time=12.0,
        end_time=18.0,
        speaker_label="SPEAKER_00",
    )
    m2 = repo.create(title="前端体验讨论", source="live", status="ready")
    repo.append_live_segment(
        m2,
        text="系统音频双轨采集需要处理共享结束事件。",
        start_time=45.0,
        end_time=52.0,
        speaker_label="SPEAKER_01",
    )

    gateway = LLMGateway(LLMConfig(enabled=False))
    res = await ask_across_meetings(repo, gateway, question="声纹缓存什么时候完成？")
    assert res["source"] == "extractive"
    assert len(res["citations"]) >= 1
    assert res["citations"][0]["meeting_id"] == m1

    r_api = client.post("/v1/meetings/ask", json={"question": "系统音频双轨采集"})
    assert r_api.status_code == 200
    data = r_api.json()
    assert data["citations"]
    assert data["citations"][0]["meeting_id"] == m2

    set_hotword_repos(None, None)


async def test_webhook_ssrf_signing_and_settings_api(tmp_path: Path, monkeypatch):
    db = Database(tmp_path / "wh.db")
    settings_repo = SettingsRepository(db)

    with pytest.raises(EndpointSecurityError):
        save_webhook_config(
            settings_repo,
            enabled=True,
            url="https://example.com/hook",
            allow_public=False,
        )

    saved = save_webhook_config(
        settings_repo,
        enabled=True,
        url="http://127.0.0.1:9000/hook",
        allow_public=False,
        secret="my-secret",
    )
    assert saved["has_secret"] is True
    assert get_webhook_config(settings_repo, mask_secret=True)["enabled"] is True

    captured: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["event"] = request.headers.get("x-matrix-event")
        captured["sig"] = request.headers.get("x-matrix-signature")
        captured["body"] = request.content
        return httpx.Response(200, json={"ok": True})

    result = await dispatch_webhook_event(
        settings_repo,
        "meeting.completed",
        {"meeting_id": "m-1"},
        transport=httpx.MockTransport(handler),
    )
    assert result == {"sent": True, "status_code": 200}
    assert captured["event"] == "meeting.completed"
    expected_sig = "sha256=" + hmac.new(
        b"my-secret", captured["body"], hashlib.sha256
    ).hexdigest()
    assert captured["sig"] == expected_sig
    parsed = json.loads(captured["body"])
    assert parsed["event"] == "meeting.completed"
    assert parsed["data"]["meeting_id"] == "m-1"

    application = _build_test_app(tmp_path, monkeypatch)
    client = TestClient(application)
    r_put = client.put(
        "/v1/settings/webhook",
        json={
            "enabled": True,
            "url": "http://127.0.0.1:9123/webhook",
            "allow_public": False,
            "secret": "api-secret",
        },
    )
    assert r_put.status_code == 200
    assert r_put.json()["has_secret"] is True

    r_get = client.get("/v1/settings/webhook")
    assert r_get.status_code == 200
    assert r_get.json()["url"] == "http://127.0.0.1:9123/webhook"


async def test_qwen3_asr_injects_hotwords_context_with_cap_and_fallback(tmp_path: Path):
    from app.services.hotwords import save_hotwords_config, set_hotword_repos
    from engine.asr_engine import ASREngine

    db = Database(tmp_path / "hw_qwen3.db")
    settings_repo = SettingsRepository(db)
    words = [f"Term{i}" for i in range(40)]
    save_hotwords_config(settings_repo, words=words, include_people=False)
    set_hotword_repos(settings_repo, None)

    calls: list[dict] = []

    class FakeQwenModel:
        forced_aligner = None

        def transcribe(self, **kwargs):
            calls.append(kwargs)
            return [SimpleNamespace(text="hello Term0", time_stamps=None)]

    engine = ASREngine.__new__(ASREngine)
    engine.asr_model = FakeQwenModel()
    engine.config = SimpleNamespace(asr_word_timestamps=False)
    engine._prepare_and_check = lambda audio, _prep: audio

    res = await engine.run_asr(np.ones(16000, dtype=np.float32) * 0.1)
    assert res["text"] == "hello Term0"
    assert len(calls) == 1
    ctx = calls[0]["context"]
    assert "Term0" in ctx
    assert "Term29" in ctx
    assert "Term30" not in ctx

    class LegacyQwenModel:
        forced_aligner = None

        def transcribe(self, audio, return_time_stamps=False):
            return [SimpleNamespace(text="legacy ok", time_stamps=None)]

    engine.asr_model = LegacyQwenModel()
    res_legacy = await engine.run_asr(np.ones(16000, dtype=np.float32) * 0.1)
    assert res_legacy["text"] == "legacy ok"


def test_word_alignment_keeps_punctuation_and_absorbs_flicker():
    from app.services.speaker_alignment import align_speakers_to_segments

    turns = [
        (0.0, 2.0, "SPEAKER_00"),
        (2.0, 2.35, "SPEAKER_01"),
        (2.35, 5.0, "SPEAKER_00"),
        (5.0, 8.0, "SPEAKER_02"),
    ]
    asr_segments = [
        {
            "start": 0.0,
            "end": 8.0,
            "text": "我们今天开会，确定方案。",
            "words": [
                {"text": "我们", "start": 0.2, "end": 1.0},
                {"text": "今天", "start": 1.1, "end": 1.9},
                {"text": "开会", "start": 2.0, "end": 2.35},
                {"text": "，", "start": 2.35, "end": 2.4},
                {"text": "确定", "start": 2.5, "end": 4.8},
                {"text": "。", "start": 5.05, "end": 5.1},
                {"text": "收到", "start": 5.2, "end": 7.0},
            ],
        }
    ]
    aligned = align_speakers_to_segments(turns, asr_segments)
    assert len(aligned) == 2
    assert aligned[0]["speaker"] == "SPEAKER_00"
    assert aligned[0]["text"] == "我们今天开会，确定。"
    assert aligned[1]["speaker"] == "SPEAKER_02"
    assert aligned[1]["text"] == "收到"


def test_recluster_diarization_turns_fixes_pyannote_split_and_merge():
    from app.services.meeting_processor import MeetingProcessor

    sr = 16000
    audio = np.ones(12 * sr, dtype=np.float32) * 0.1
    # Mock speaker engine: turns 0 & 1 have same voice (+x), turn 2 has orthogonal voice (+y)
    class FakeSpeakerEngine:
        def extract_feat(self, piece):
            # Distinguish by start sample encoded? Use length-independent check via call counter
            pass

    calls = {"n": 0}
    vecs = [
        np.array([1.0, 0.0, 0.0], dtype=np.float32),
        np.array([0.95, 0.1, 0.0], dtype=np.float32),
        np.array([0.0, 1.0, 0.0], dtype=np.float32),
    ]

    class SeqSpeakerEngine:
        def extract_feat(self, _piece):
            v = vecs[calls["n"]]
            calls["n"] += 1
            return v, 2.0

    # Pyannote wrongly split turn 0 & 1 into SPEAKER_03 & SPEAKER_00, and merged turn 2 into SPEAKER_03
    turns = [
        (0.0, 2.0, "SPEAKER_03"),
        (2.1, 5.0, "SPEAKER_00"),
        (6.0, 9.0, "SPEAKER_03"),
    ]
    out = MeetingProcessor._recluster_diarization_turns(
        audio, turns, SeqSpeakerEngine(), distance_threshold=0.45
    )
    assert len(out) == 2
    assert out[0][2] == "SPEAKER_00"
    assert out[0][0] == 0.0 and out[0][1] == 5.0
    assert out[1][2] == "SPEAKER_01"


def test_long_turn_change_point_detection_splits_missed_switch():
    from app.services.meeting_processor import MeetingProcessor

    sr = 16000
    audio = np.ones(10 * sr, dtype=np.float32) * 0.1
    v_a = np.array([1.0, 0.0], dtype=np.float32)
    v_b = np.array([0.0, 1.0], dtype=np.float32)
    # Windows at 0.0..2.5, 1.5..4.0, 3.0..5.5, 4.5..7.0, 6.0..8.5, 7.5..10.0
    seq = [v_a, v_a, v_a, v_b, v_b, v_b]
    state = {"i": 0}

    class WindowSpeakerEngine:
        def extract_feat(self, _piece):
            idx = min(state["i"], len(seq) - 1)
            state["i"] += 1
            return seq[idx], 2.5

    split = MeetingProcessor._split_long_turns_by_change_points(
        audio,
        [(0.0, 10.0, "SPEAKER_00")],
        WindowSpeakerEngine(),
        min_split_turn_sec=8.0,
        hop_sec=1.5,
    )
    assert len(split) == 2
    assert split[0][0] == 0.0 and 4.0 <= split[0][1] <= 6.0
    assert split[1][1] == 10.0


def test_webhook_feishu_dingtalk_slack_payloads(tmp_path: Path):
    from app.services.webhook import build_webhook_delivery

    db = Database(tmp_path / "wh_fmt.db")
    repo = SettingsRepository(db)

    save_webhook_config(
        repo,
        enabled=True,
        url="http://127.0.0.1:9000/feishu",
        fmt="feishu",
        allow_public=False,
        secret="fs-sec",
    )
    cfg = get_webhook_config(repo, mask_secret=False)
    url, headers, body = build_webhook_delivery(
        cfg, "meeting.completed", {"title": "周会", "duration_sec": 95}, now_sec=1700000000
    )
    parsed = json.loads(body)
    assert parsed["msg_type"] == "text"
    assert "周会" in parsed["content"]["text"]
    assert parsed["timestamp"] == "1700000000"
    assert parsed["sign"]

    save_webhook_config(
        repo,
        enabled=True,
        url="http://127.0.0.1:9000/ding",
        fmt="dingtalk",
        allow_public=False,
        secret="dt-sec",
    )
    cfg_dt = get_webhook_config(repo, mask_secret=False)
    url_dt, _, body_dt = build_webhook_delivery(
        cfg_dt, "note.generated", {"meeting_id": "m1", "note_type": "summary"}, now_sec=1700000000
    )
    assert "timestamp=1700000000000&sign=" in url_dt
    assert json.loads(body_dt)["msgtype"] == "markdown"

    save_webhook_config(
        repo,
        enabled=True,
        url="http://127.0.0.1:9000/slack",
        fmt="slack",
        allow_public=False,
    )
    cfg_sl = get_webhook_config(repo, mask_secret=False)
    _, _, body_sl = build_webhook_delivery(
        cfg_sl, "webhook.test", {"message": "hello slack"}, now_sec=1700000000
    )
    assert json.loads(body_sl) == {"text": "hello slack"}


async def test_cross_meeting_qa_hybrid_semantic_fallback(tmp_path: Path):
    db = Database(tmp_path / "qa_hybrid.db")
    repo = MeetingRepository(db)
    mid = repo.create(title="交付评审", source="upload", status="ready")
    repo.append_live_segment(
        mid,
        text="下周三交付计划存在延期风险，需要加派测试资源。",
        start_time=20.0,
        end_time=28.0,
        speaker_label="SPEAKER_00",
    )
    # Query uses paraphrased wording without exact FTS phrase match
    gateway = LLMGateway(LLMConfig(enabled=False))
    res = await ask_across_meetings(repo, gateway, question="交付计划会不会延期？")
    assert res["citations"]
    assert res["citations"][0]["meeting_id"] == mid


def test_audio_preprocess_loudness_and_dc_removal():
    from app.services.audio_preprocess import normalize_for_speaker_embedding

    t = np.linspace(0, 1.0, 16000, dtype=np.float32)
    quiet_dc = 0.005 * np.sin(2 * np.pi * 440.0 * t) + 0.15
    cleaned = normalize_for_speaker_embedding(quiet_dc, 16000)
    assert abs(float(np.mean(cleaned))) < 0.01
    rms = float(np.sqrt(np.mean(cleaned * cleaned)))
    assert 0.02 <= rms <= 0.12


def test_multi_prototype_matching_and_adaptive_snorm():
    from app.services.voice_matcher import adaptive_snorm, match_person

    # Person A has 3 samples across two distinct device clusters (+x and +y)
    # Single centroid would be [0.707, 0.707, 0], whereas multi-prototype preserves both
    v_dev1_a = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
    v_dev1_b = np.array([0.98, 0.1, 0.0, 0.0], dtype=np.float32)
    v_dev2 = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
    samples = [
        {"person_id": "pA", "model_id": "m1", "embedding": v_dev1_a.tobytes(), "quality_score": 0.9, "effective_speech_sec": 5.0},
        {"person_id": "pA", "model_id": "m1", "embedding": v_dev1_b.tobytes(), "quality_score": 0.9, "effective_speech_sec": 5.0},
        {"person_id": "pA", "model_id": "m1", "embedding": v_dev2.tobytes(), "quality_score": 0.9, "effective_speech_sec": 5.0},
    ]
    pid, score = match_person(v_dev2, samples, threshold=0.80, margin=0.03, model_id="m1")
    assert pid == "pA"
    assert score >= 0.82

    probe = np.ones(16, dtype=np.float32) / np.sqrt(16)
    z = adaptive_snorm(0.85, probe, probe)
    assert z > 1.5


async def test_diarization_lm_semantic_refinement_and_api(tmp_path: Path, monkeypatch):
    application = _build_test_app(tmp_path, monkeypatch)
    client = TestClient(application)
    repo: MeetingRepository = application.state.meeting_repo

    mid = repo.create(title="语义校准测试", source="live", status="ready")
    repo.append_live_segment(
        mid,
        text="今天我们主要讨论一下下周",
        start_time=0.0,
        end_time=2.5,
        speaker_label="SPEAKER_00",
    )
    repo.append_live_segment(
        mid,
        text="的发布计划。",
        start_time=2.6,
        end_time=3.3,
        speaker_label="SPEAKER_01",
    )
    repo.append_live_segment(
        mid,
        text="大家看看时间节点有没有问题。",
        start_time=3.4,
        end_time=6.0,
        speaker_label="SPEAKER_00",
    )

    r = client.post(f"/v1/meetings/{mid}/speakers/refine-semantic")
    assert r.status_code == 200
    body = r.json()
    assert body["updated"] == 1
    detail = repo.detail(mid)
    assert detail is not None
    spk_ids = {s["meeting_speaker_id"] for s in detail["segments"]}
    assert len(spk_ids) == 1


def test_diarizen_optional_provider_graceful_when_missing():
    from app.services.diarizen_diarization import DiariZenDiarizer

    dz = DiariZenDiarizer()
    if not dz.enabled:
        assert dz.diarize("nonexistent.wav") == []
        assert dz.last_error
