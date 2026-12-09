"""Reproducible benchmark harness for diarization, voice matching, and chunking."""
from __future__ import annotations

import time
import numpy as np

from app.services.audio_files import plan_audio_chunks
from app.services.local_diarization import LocalClusteringDiarizer
from app.services.voice_matcher import match_person


def run_benchmark() -> dict[str, float]:
    sr = 16000
    # 1. Chunking speed on 30-minute synthetic audio
    long_audio = np.random.randn(sr * 1800).astype(np.float32) * 0.05
    t0 = time.perf_counter()
    chunks = plan_audio_chunks(long_audio, sr, 90.0, 1.0)
    chunk_ms = (time.perf_counter() - t0) * 1000.0

    # 2. Diarization accuracy on 3-speaker synthetic conversation
    conv = np.zeros(sr * 18, dtype=np.float32)
    conv[int(0.2 * sr) : int(5.0 * sr)] = 0.10
    conv[int(5.6 * sr) : int(11.0 * sr)] = 0.25
    conv[int(11.6 * sr) : int(17.5 * sr)] = 0.40

    def mock_extract(piece: np.ndarray):
        amp = float(np.mean(np.abs(piece)))
        if amp < 0.17:
            return np.array([1.0, 0.0, 0.0], dtype=np.float32), len(piece) / sr
        if amp < 0.32:
            return np.array([0.0, 1.0, 0.0], dtype=np.float32), len(piece) / sr
        return np.array([0.0, 0.0, 1.0], dtype=np.float32), len(piece) / sr

    diarizer = LocalClusteringDiarizer(extract_fn=mock_extract)
    t1 = time.perf_counter()
    turns = diarizer.diarize_waveform(conv, sample_rate=sr)
    diar_ms = (time.perf_counter() - t1) * 1000.0

    # 3. Voice matching Top-1 & outlier rejection
    model_id = "speaker:bench:v1:dim=3:norm=l2"
    samples = [
        {"person_id": "alice", "embedding": np.array([1, 0, 0], np.float32).tobytes(), "model_id": model_id, "quality_score": 0.9, "effective_speech_sec": 5.0},
        {"person_id": "alice", "embedding": np.array([0.99, 0.02, 0], np.float32).tobytes(), "model_id": model_id, "quality_score": 0.9, "effective_speech_sec": 5.0},
        {"person_id": "alice", "embedding": np.array([0, 1, 0], np.float32).tobytes(), "model_id": model_id, "quality_score": 0.4, "effective_speech_sec": 1.0},
        {"person_id": "bob", "embedding": np.array([0, 1, 0], np.float32).tobytes(), "model_id": model_id, "quality_score": 0.9, "effective_speech_sec": 5.0},
        {"person_id": "bob", "embedding": np.array([0.02, 0.99, 0], np.float32).tobytes(), "model_id": model_id, "quality_score": 0.9, "effective_speech_sec": 5.0},
    ]
    pid, score = match_person(np.array([0, 1, 0], np.float32), samples, model_id=model_id)
    return {
        "chunk_plan_30m_ms": round(chunk_ms, 2),
        "chunk_count": len(chunks),
        "diarize_turns": len(turns),
        "diarize_ms": round(diar_ms, 2),
        "voice_match_ok": 1.0 if pid == "bob" and score > 0.9 else 0.0,
    }


if __name__ == "__main__":
    print(run_benchmark())
