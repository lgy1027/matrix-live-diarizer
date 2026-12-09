"""Tests for local clustering diarizer, outlier-resistant voice matching, and fallback."""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np

from app.services.local_diarization import (
    LocalClusteringDiarizer,
    cluster_embeddings,
    detect_speech_regions,
)
from app.services.meeting_processor import MeetingProcessor
from app.services.voice_matcher import match_person
from app.services.voice_sample_quality import detect_multi_speaker_contamination


def _sample(person_id: str, vec: list[float], model_id: str = "speaker:test:v1:dim=3:norm=l2"):
    arr = np.asarray(vec, dtype=np.float32)
    return {
        "person_id": person_id,
        "embedding": arr.tobytes(),
        "model_id": model_id,
        "quality_score": 0.9,
        "effective_speech_sec": 4.0,
    }


def test_detect_speech_regions_bridges_short_pauses_and_skips_silence():
    sr = 16000
    audio = np.zeros(sr * 6, dtype=np.float32)
    # 0.5s - 2.0s speech
    audio[int(0.5 * sr) : int(2.0 * sr)] = 0.08
    # 0.15s short pause bridged -> 2.15s - 3.5s speech
    audio[int(2.15 * sr) : int(3.5 * sr)] = 0.08
    # 4.5s - 5.5s second speech region
    audio[int(4.5 * sr) : int(5.5 * sr)] = 0.08

    regions = detect_speech_regions(audio, sr)
    assert len(regions) == 2
    assert regions[0][0] <= 0.55 and regions[0][1] >= 3.45
    assert regions[1][0] <= 4.55 and regions[1][1] >= 5.45


def test_cluster_embeddings_separates_single_and_multi_speakers():
    single = np.array(
        [[1.0, 0.05, 0.0], [0.98, -0.04, 0.02], [0.99, 0.01, -0.03]],
        dtype=np.float32,
    )
    assert len(set(cluster_embeddings(single))) == 1

    two_speakers = np.array(
        [
            [1.0, 0.0, 0.0],
            [0.97, 0.05, 0.0],
            [0.0, 1.0, 0.0],
            [0.04, 0.98, 0.0],
            [0.99, -0.02, 0.0],
        ],
        dtype=np.float32,
    )
    labels = cluster_embeddings(two_speakers)
    assert len(set(labels)) == 2
    assert labels[0] == labels[1] == labels[4]
    assert labels[2] == labels[3]
    assert labels[0] != labels[2]


def test_local_clustering_diarizer_recovers_speaker_turns():
    sr = 16000
    # Tag speaker A with amplitude 0.1 and speaker B with amplitude 0.25.
    audio = np.zeros(sr * 10, dtype=np.float32)
    audio[int(0.2 * sr) : int(3.0 * sr)] = 0.10
    audio[int(3.6 * sr) : int(6.4 * sr)] = 0.25
    audio[int(7.0 * sr) : int(9.8 * sr)] = 0.10

    def fake_extract(chunk: np.ndarray):
        amp = float(np.mean(np.abs(chunk)))
        vec = np.array([1.0, 0.0, 0.0] if amp < 0.17 else [0.0, 1.0, 0.0], dtype=np.float32)
        return vec, len(chunk) / float(sr)

    diarizer = LocalClusteringDiarizer(extract_fn=fake_extract)
    turns = diarizer.diarize_waveform(audio, sample_rate=sr)
    assert len(turns) == 3
    assert turns[0][2] == "SPEAKER_00"
    assert turns[1][2] == "SPEAKER_01"
    assert turns[2][2] == "SPEAKER_00"


def test_meeting_processor_falls_back_to_local_clustering_without_hf_token(monkeypatch):
    class DisabledPyannote:
        enabled = False
        last_error = "HF_TOKEN 未设置"

    monkeypatch.setattr(
        "app.services.pyannote_diarization.get_pyannote_diarizer",
        lambda: DisabledPyannote(),
    )

    sr = 16000
    audio = np.zeros(sr * 8, dtype=np.float32)
    audio[int(0.2 * sr) : int(3.5 * sr)] = 0.10
    audio[int(4.2 * sr) : int(7.6 * sr)] = 0.25

    class FakeSpeaker:
        def extract_feat(self, chunk: np.ndarray):
            amp = float(np.mean(np.abs(chunk)))
            vec = np.array([1.0, 0.0, 0.0] if amp < 0.17 else [0.0, 1.0, 0.0], dtype=np.float32)
            return vec, len(chunk) / float(sr)

    runtime = SimpleNamespace(snapshot=lambda: SimpleNamespace(asr=None, speaker=FakeSpeaker()))
    processor = MeetingProcessor(None, None, runtime)
    segments = [
        {"text": "第一段", "start": 0.2, "end": 3.5, "speaker": None},
        {"text": "第二段", "start": 4.2, "end": 7.6, "speaker": None},
    ]
    aligned, status, error = processor._offline_diarize("dummy.wav", segments, audio)
    assert status == "completed"
    assert error is None
    assert processor._last_diarization_provider == "local-clustering"
    assert aligned[0]["speaker"] != aligned[1]["speaker"]


def test_voice_matcher_resists_single_dirty_sample_hijack():
    # Alice has 1 dirty sample matching query [0, 1, 0], plus 3 real samples [1, 0, 0].
    # Old max() logic would let Alice's 1 dirty sample score 1.0 and tie/beat Bob!
    samples = [
        _sample("alice", [1.0, 0.0, 0.0]),
        _sample("alice", [0.99, 0.02, 0.0]),
        _sample("alice", [0.98, -0.02, 0.0]),
        _sample("alice", [0.0, 1.0, 0.0]),
        _sample("bob", [0.0, 1.0, 0.0]),
        _sample("bob", [0.02, 0.99, 0.0]),
    ]
    person_id, score = match_person(
        np.array([0.0, 1.0, 0.0], dtype=np.float32),
        samples,
        threshold=0.78,
        margin=0.05,
        model_id="speaker:test:v1:dim=3:norm=l2",
    )
    assert person_id == "bob"
    assert score > 0.95


async def test_match_known_people_filters_outlier_bleed_piece():
    sr = 16000
    audio = np.zeros(sr * 12, dtype=np.float32)
    # 3 clean segments for SPEAKER_00 (amplitude 0.1) + 1 diarization-bleed segment (amplitude 0.3)
    audio[0 : 2 * sr] = 0.1
    audio[3 * sr : 5 * sr] = 0.1
    audio[6 * sr : 8 * sr] = 0.1
    audio[9 * sr : 11 * sr] = 0.3

    class FakeSpeaker:
        def extract_feat(self, chunk: np.ndarray):
            amp = float(np.mean(np.abs(chunk)))
            vec = np.array([1.0, 0.0, 0.0] if amp < 0.2 else [0.0, 1.0, 0.0], dtype=np.float32)
            return vec, len(chunk) / float(sr)

    class FakeInference:
        class _Ctx:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        def offline(self):
            return self._Ctx()

    recorded = []

    class FakeMeetingRepo:
        def suggest_speaker(self, meeting_id, label, person_id, score, **kwargs):
            recorded.append((label, {"person_id": person_id, "confidence": score, **kwargs}))

    class FakePeopleRepo:
        def matching_samples(self, model_id, dim):
            return [
                _sample("alice", [1.0, 0.0, 0.0], model_id=model_id),
                _sample("alice", [0.99, 0.02, 0.0], model_id=model_id),
            ]

    processor = MeetingProcessor(
        FakeMeetingRepo(),
        None,
        SimpleNamespace(inference=FakeInference()),
        people_repo=FakePeopleRepo(),
    )
    segments = [
        {"speaker": "SPEAKER_00", "start": 0.0, "end": 2.0},
        {"speaker": "SPEAKER_00", "start": 3.0, "end": 5.0},
        {"speaker": "SPEAKER_00", "start": 6.0, "end": 8.0},
        {"speaker": "SPEAKER_00", "start": 9.0, "end": 11.0},
    ]
    await processor._match_known_people("m-1", audio, segments, FakeSpeaker())
    assert len(recorded) == 1
    assert recorded[0][1]["person_id"] == "alice"
    assert recorded[0][1]["confidence"] > 0.99


def test_detect_multi_speaker_contamination_flags_mixed_enrollment_clip():
    sr = 16000
    audio = np.ones(sr * 4, dtype=np.float32) * 0.1
    audio[2 * sr :] = 0.3

    def fake_batch(chunks):
        out = []
        for chunk in chunks:
            amp = float(np.mean(np.abs(chunk)))
            vec = np.array([1.0, 0.0, 0.0] if amp < 0.2 else [0.0, 1.0, 0.0], dtype=np.float32)
            out.append((vec, len(chunk) / float(sr)))
        return out

    contaminated, min_sim = detect_multi_speaker_contamination(audio, sr, fake_batch)
    assert contaminated is True
    assert min_sim < 0.45


def test_detect_multi_speaker_contamination_ignores_quiet_pauses_and_single_outlier():
    sr = 16000
    audio = np.ones(sr * 10, dtype=np.float32) * 0.15
    # 模拟中间一段较轻的背景底噪/停顿（仍高于旧版 0.008 绝对阈值，但远低于主说话人）
    audio[3 * sr : 5 * sr] = 0.015

    calls = 0

    def fake_batch(chunks):
        nonlocal calls
        calls += 1
        out = []
        for idx, chunk in enumerate(chunks):
            # 模拟偶发 1 帧发音异常/换气导致单个窗口向量偏离，其余均为同一说话人
            vec = np.array([0.0, 1.0, 0.0] if idx == len(chunks) - 1 else [1.0, 0.0, 0.0], dtype=np.float32)
            out.append((vec, len(chunk) / float(sr)))
        return out

    contaminated, _ = detect_multi_speaker_contamination(audio, sr, fake_batch)
    assert calls == 1
    assert contaminated is False


def test_local_diarizer_uses_batch_fn_when_provided():
    sr = 16000
    audio = np.zeros(sr * 8, dtype=np.float32)
    audio[int(0.2 * sr) : int(3.2 * sr)] = 0.10
    audio[int(4.0 * sr) : int(7.5 * sr)] = 0.25
    batch_calls = []

    def fake_batch(chunks):
        batch_calls.append(len(chunks))
        out = []
        for chunk in chunks:
            amp = float(np.mean(np.abs(chunk)))
            vec = np.array([1.0, 0.0, 0.0] if amp < 0.17 else [0.0, 1.0, 0.0], dtype=np.float32)
            out.append((vec, len(chunk) / float(sr)))
        return out

    diarizer = LocalClusteringDiarizer(extract_batch_fn=fake_batch)
    turns = diarizer.diarize_waveform(audio, sample_rate=sr)
    assert len(batch_calls) == 1
    assert len(turns) == 2
    assert turns[0][2] != turns[1][2]


def test_smooth_speaker_labels_and_absorb_micro_turns():
    from app.services.local_diarization import absorb_micro_turns, smooth_speaker_labels

    embs = np.array(
        [
            [1.0, 0.0, 0.0],
            [0.98, 0.2, 0.0],
            [0.6, 0.8, 0.0],
            [0.99, 0.14, 0.0],
            [1.0, 0.0, 0.0],
        ],
        dtype=np.float32,
    )
    embs = embs / np.linalg.norm(embs, axis=1, keepdims=True)
    assert smooth_speaker_labels([0, 0, 1, 0, 0], embs) == [0, 0, 0, 0, 0]

    turns = [
        (0.0, 4.0, "SPEAKER_00"),
        (4.2, 4.7, "SPEAKER_01"),
        (4.9, 9.0, "SPEAKER_00"),
    ]
    merged = absorb_micro_turns(turns, min_turn_sec=0.9, max_gap_sec=0.6)
    assert merged == [(0.0, 9.0, "SPEAKER_00")]


def test_transcribe_speaker_turns_splits_timestamp_less_asr_by_speaker():
    import asyncio
    from types import SimpleNamespace

    sr = 16000
    audio = np.ones(sr * 10, dtype=np.float32) * 0.1
    calls = []

    class FakeASR:
        async def run_asr(self, chunk, use_preprocessing=True):
            calls.append(len(chunk) / float(sr))
            idx = len(calls)
            return {
                "text": f"speaker turn {idx}",
                "timestamp_granularity": "none",
                "is_final": True,
            }

    class FakeSlot:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

    runtime = SimpleNamespace(inference=SimpleNamespace(offline=lambda: FakeSlot()))
    processor = MeetingProcessor(None, None, runtime)
    turns = [
        (0.0, 2.0, "SPEAKER_00"),
        (2.4, 4.5, "SPEAKER_00"),
        (5.0, 9.5, "SPEAKER_01"),
    ]
    segments = asyncio.run(processor._transcribe_speaker_turns("job-1", FakeASR(), audio, turns))
    assert len(segments) == 2
    assert segments[0]["speaker"] == "SPEAKER_00"
    assert segments[0]["start"] == 0.0
    assert segments[0]["end"] == 4.5
    assert segments[1]["speaker"] == "SPEAKER_01"
    assert segments[1]["start"] == 5.0
    assert segments[1]["end"] == 9.5


def test_split_mixed_speaker_clusters_separates_enrolled_person(tmp_path):
    from app.repositories.database import Database
    from app.repositories.people import PeopleRepository

    db = Database(tmp_path / "split.db")
    people_repo = PeopleRepository(db)
    pid = people_repo.create("Alice")
    model_id = "speaker:test:v1:dim=3:norm=l2"
    vec_alice = np.array([1.0, 0.0, 0.0], dtype=np.float32)
    people_repo.add_sample(
        pid,
        audio_path=str(tmp_path / "a.wav"),
        duration_sec=5.0,
        embedding=vec_alice.tobytes(),
        embedding_dim=3,
        model_name=model_id,
        quality_score=0.95,
        effective_speech_sec=4.5,
    )

    sr = 16000
    audio = np.ones(sr * 12, dtype=np.float32) * 0.2

    class FakeSpeaker:
        model_id = "speaker:test:v1:dim=3:norm=l2"
        embedding_dim = 3

        def extract_feat(self, chunk):
            # Segments <= 3.2s are Alice, >= 3.5s are Stranger (who dominates cluster centroid)
            if len(chunk) <= int(3.2 * sr):
                return np.array([1.0, 0.0, 0.0], dtype=np.float32), len(chunk) / float(sr)
            return np.array([0.0, 1.0, 0.0], dtype=np.float32), len(chunk) / float(sr)

    processor = MeetingProcessor(None, None, None, people_repo=people_repo)
    segments = [
        {"start": 0.0, "end": 4.0, "text": "stranger1", "speaker": "SPEAKER_00"},
        {"start": 4.0, "end": 8.0, "text": "stranger2", "speaker": "SPEAKER_00"},
        {"start": 8.5, "end": 11.5, "text": "alice", "speaker": "SPEAKER_00"},
    ]
    split = processor._split_mixed_speaker_clusters(audio, segments, FakeSpeaker())
    assert split[0]["speaker"] == "SPEAKER_00"
    assert split[1]["speaker"] == "SPEAKER_00"
    assert split[2]["speaker"] != "SPEAKER_00"
