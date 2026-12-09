"""Active voiceprint enrollment from user-confirmed meeting speakers."""
from __future__ import annotations

import hashlib
import logging
import math
import uuid
import wave
from pathlib import Path

import numpy as np

from app.config import config
from app.services.voice_sample_quality import (
    assess_voice_sample,
    detect_multi_speaker_contamination,
)
from engine.speaker.speaker_factory import embedding_model_id

logger = logging.getLogger("Matrix_People")

AUTO_ENROLL_MAX_STRONG = 4
AUTO_ENROLL_MAX_TOTAL = 6


def auto_enroll_confirmed_speaker(
    meeting_repo: object,
    people_repo: object,
    speaker_engine: object,
    *,
    meeting_id: str,
    speaker_id: str,
    person_id: str | None,
) -> str | None:
    """Silently add one clean meeting slice when a user confirms a speaker's identity."""
    if (
        not person_id
        or meeting_repo is None
        or people_repo is None
        or speaker_engine is None
        or not hasattr(speaker_engine, "extract_feat")
        or not hasattr(people_repo, "add_sample")
    ):
        return None
    try:
        model_id = embedding_model_id(speaker_engine)
        if hasattr(people_repo, "count_strong_samples"):
            if people_repo.count_strong_samples(person_id, model_id) >= AUTO_ENROLL_MAX_STRONG:
                return None
        if hasattr(people_repo, "get"):
            person_row = people_repo.get(person_id)
            if person_row is None:
                return None
            if int(person_row.get("sample_count") or 0) >= AUTO_ENROLL_MAX_TOTAL:
                return None

        detail = meeting_repo.detail(meeting_id)
        if not detail:
            return None
        audio_path = Path(detail["meeting"].get("audio_path") or "")
        if not audio_path.is_file():
            return None

        segs = sorted(
            (
                s
                for s in detail.get("segments", [])
                if s.get("meeting_speaker_id") == speaker_id
                and float(s.get("end_time", 0)) - float(s.get("start_time", 0)) >= 1.5
            ),
            key=lambda s: float(s["end_time"]) - float(s["start_time"]),
            reverse=True,
        )
        if not segs:
            return None

        selected: list[tuple[float, float]] = []
        total_sec = 0.0
        for seg in segs:
            st = max(0.0, float(seg["start_time"]))
            dur = float(seg["end_time"]) - st
            take = min(dur, 10.0 - total_sec)
            if take < 1.0:
                continue
            selected.append((st, take))
            total_sec += take
            if total_sec >= 10.0:
                break
        if total_sec < 3.0:
            return None

        sr = config.audio.sample_rate
        chunks: list[np.ndarray] = []
        if audio_path.suffix.lower() == ".wav":
            with wave.open(str(audio_path), "rb") as wf:
                wav_sr = wf.getframerate()
                wav_ch = wf.getnchannels()
                wav_sw = wf.getsampwidth()
                if wav_sr == sr and wav_ch == 1 and wav_sw == 2:
                    total_frames = wf.getnframes()
                    for offset_sec, dur_sec in selected:
                        s_frame = max(0, int(offset_sec * sr))
                        n_frames = min(total_frames - s_frame, int(dur_sec * sr))
                        if n_frames <= 0:
                            continue
                        wf.setpos(s_frame)
                        raw_pcm = wf.readframes(n_frames)
                        arr = np.frombuffer(raw_pcm, dtype="<i2").astype(np.float32) / 32768.0
                        if arr.size:
                            chunks.append(arr)
        if not chunks:
            import librosa

            for offset_sec, dur_sec in selected:
                piece, _ = librosa.load(
                    str(audio_path), sr=sr, mono=True, offset=offset_sec, duration=dur_sec
                )
                arr = np.asarray(piece, dtype=np.float32)
                if arr.size:
                    chunks.append(arr)
        if not chunks:
            return None

        sample_audio = np.concatenate(chunks).astype(np.float32)
        assessment = assess_voice_sample(sample_audio, sr)
        if (
            assessment.quality_score < 0.65
            or assessment.effective_speech_sec < 3.0
            or assessment.noise_like
        ):
            return None

        batch_fn = getattr(speaker_engine, "extract_feat_batch", None)
        if callable(batch_fn):
            contaminated, _ = detect_multi_speaker_contamination(sample_audio, sr, batch_fn)
            if contaminated:
                return None

        pcm16 = (np.clip(sample_audio, -1.0, 1.0) * 32767.0).astype("<i2")
        audio_sha256 = hashlib.sha256(pcm16.tobytes()).hexdigest()
        if hasattr(people_repo, "has_sample_hash") and people_repo.has_sample_hash(
            person_id, audio_sha256
        ):
            return None

        emb_res = speaker_engine.extract_feat(sample_audio)
        emb = emb_res[0] if isinstance(emb_res, tuple) else emb_res
        if emb is None:
            return None
        vec = np.asarray(emb, dtype=np.float32).reshape(-1)
        norm = float(np.linalg.norm(vec))
        if not vec.size or not np.isfinite(vec).all() or norm <= 1e-8 or not math.isfinite(norm):
            return None
        vec = vec / norm

        person_dir = Path(config.storage.media_dir) / "voiceprints" / person_id
        person_dir.mkdir(parents=True, exist_ok=True)
        target = person_dir / f"{uuid.uuid4()}.wav"
        with wave.open(str(target), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm16.tobytes())

        sample_id = people_repo.add_sample(
            person_id,
            audio_path=str(target),
            duration_sec=float(sample_audio.size) / float(sr),
            embedding=vec.tobytes(),
            embedding_dim=int(vec.size),
            model_name=embedding_model_id(speaker_engine, int(vec.size)),
            quality_score=assessment.quality_score,
            effective_speech_sec=assessment.effective_speech_sec,
            audio_sha256=audio_sha256,
        )
        logger.info(
            "[people] 已从确认会议 %s 自动沉淀高质量声样 %s -> person=%s (quality=%.2f)",
            meeting_id, sample_id, person_id, assessment.quality_score,
        )
        return sample_id
    except Exception as exc:
        logger.debug("[people] 确认会议自动沉淀声样跳过: %s", exc)
        return None
