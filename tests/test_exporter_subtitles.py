"""Tests for sentence-grouped SRT/VTT export, spectral clustering, S-Norm, and benchmark."""
from __future__ import annotations

import numpy as np

from app.services.exporter import export_srt, export_vtt
from app.services.local_diarization import cluster_embeddings
from app.services.voice_matcher import apply_snorm
from benchmarks.eval_diarization_and_speaker import run_benchmark


def test_export_srt_and_vtt_group_sentences_cleanly():
    segments = [
        {
            "speaker_id": "Spk_1",
            "start_time": 10.0,
            "end_time": 14.0,
            "text": "你好，世界。",
            "words": [
                {"text": "你", "start": 0.0, "end": 0.3},
                {"text": "好", "start": 0.3, "end": 0.6},
                {"text": "。", "start": 0.6, "end": 0.8},
                {"text": "世", "start": 1.0, "end": 1.3},
                {"text": "界", "start": 1.3, "end": 1.6},
                {"text": "。", "start": 1.6, "end": 1.8},
            ],
        }
    ]
    srt = export_srt(segments, {"Spk_1": "Alice"}, group_sentences=True)
    assert "[Alice] 你好。" in srt
    assert "[Alice] 世界。" in srt
    assert "00:00:10,000 --> 00:00:10,800" in srt

    vtt = export_vtt(segments, {"Spk_1": "Alice"}, group_sentences=True)
    assert "<v Alice>你好。</v>" in vtt
    assert "<v Alice>世界。</v>" in vtt


def test_spectral_clustering_separates_three_speakers():
    embs = np.array(
        [
            [1.0, 0.0, 0.0],
            [0.98, 0.05, 0.0],
            [0.0, 1.0, 0.0],
            [0.04, 0.99, 0.0],
            [0.0, 0.0, 1.0],
            [0.0, 0.03, 0.98],
        ],
        dtype=np.float32,
    )
    labels = cluster_embeddings(embs, method="spectral")
    assert len(set(labels)) == 3
    assert labels[0] == labels[1]
    assert labels[2] == labels[3]
    assert labels[4] == labels[5]


def test_apply_snorm_calibrates_scores():
    normed = apply_snorm(0.85, [0.3, 0.4, 0.35], [0.25, 0.35, 0.3])
    assert normed > 5.0
    assert apply_snorm(0.85, None, None) == 0.85


def test_benchmark_harness_passes():
    metrics = run_benchmark()
    assert metrics["diarize_turns"] == 3
    assert metrics["voice_match_ok"] == 1.0
