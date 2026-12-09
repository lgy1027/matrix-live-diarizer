"""Background backfill of cached voice-sample embeddings across speaker engines."""
from __future__ import annotations

import logging
import math
from pathlib import Path

import numpy as np

from app.config import config
from engine.speaker.speaker_factory import embedding_model_id

logger = logging.getLogger("Matrix_People")


def reembed_missing_samples(people_repo: object, speaker_engine: object) -> int:
    """Compute and cache embeddings for any voice sample lacking the active model_id."""
    if (
        people_repo is None
        or speaker_engine is None
        or not hasattr(people_repo, "samples_missing_embedding")
        or not hasattr(speaker_engine, "extract_feat")
    ):
        return 0
    model_id = embedding_model_id(speaker_engine)
    if not model_id:
        return 0
    missing = people_repo.samples_missing_embedding(model_id)
    if not missing:
        return 0

    updated = 0
    for row in missing:
        audio_path = row.get("audio_path") or ""
        if not audio_path or not Path(audio_path).is_file():
            continue
        try:
            audio_file = Path(audio_path)
            sr = config.audio.sample_rate
            audio = np.array([], dtype=np.float32)
            if audio_file.suffix.lower() == ".wav":
                import wave

                with wave.open(str(audio_file), "rb") as wf:
                    if wf.getframerate() == sr and wf.getnchannels() == 1 and wf.getsampwidth() == 2:
                        raw_pcm = wf.readframes(wf.getnframes())
                        audio = np.frombuffer(raw_pcm, dtype="<i2").astype(np.float32) / 32768.0
            if audio.size == 0:
                import librosa

                loaded, _ = librosa.load(audio_path, sr=sr, mono=True)
                audio = np.asarray(loaded, dtype=np.float32)
            if audio.size == 0:
                continue
            result = speaker_engine.extract_feat(audio)
            emb = result[0] if isinstance(result, tuple) else result
            if emb is None:
                continue
            vec = np.asarray(emb, dtype=np.float32).reshape(-1)
            norm = float(np.linalg.norm(vec))
            if not vec.size or not np.isfinite(vec).all() or norm <= 1e-8 or not math.isfinite(norm):
                continue
            vec = vec / norm
            resolved_id = embedding_model_id(speaker_engine, int(vec.size))
            people_repo.upsert_sample_embedding(
                row["id"],
                model_id=resolved_id,
                embedding_dim=int(vec.size),
                embedding=vec.tobytes(),
            )
            updated += 1
        except Exception as exc:
            logger.debug("[people] 后台重算声样向量失败 %s: %s", row.get("id"), exc)
    if updated:
        logger.info("[people] 已为新声纹引擎 %s 自动补齐 %d 条声样向量", model_id, updated)
    return updated
