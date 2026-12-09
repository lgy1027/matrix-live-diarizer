"""Pure live-audio VAD state machine, word alignment, and engine helpers."""
from __future__ import annotations

import asyncio
import logging
import re

import numpy as np

from app.config import config
from app.runtime import EngineSnapshot
from engine.speaker.speaker_factory import get_engine_info

logger = logging.getLogger("Matrix_Core")

# 实时字幕里的填充词/语气词,提升可读性。
# 只删独立出现的(前后是标点/空格/边界),避免误伤"这个方案"这类正常用法。
_FILLER_PATTERNS = [
    r"(?:^|(?<=[,，。、\s]))[嗯呃啊唉哦哈嘿哟]{1,2}(?=[,，。、\s]|$)",
    r"(?:^|(?<=[,，。、\s]))这个(?=[,，。、\s]|$)",
    r"(?:^|(?<=[,，。、\s]))那个(?=[,，。、\s]|$)",
    r"(?:^|(?<=[,，。、\s]))就是[说讲]?下?(?=[,，。、\s]|$)",
]

# 状态机常量(模块级,供测试 import)
STATE_SILENCE = 0
STATE_SPEECH = 1
SILENCE_THRESHOLD_FRAMES = 8
LOUD_RMS_THRESHOLD = 0.005
SILENCE_THRESHOLD_SECONDS = 0.8
PROCESSOR_DRAIN_TIMEOUT_SECONDS = 30.0
DEFERRED_PROCESSOR_TIMEOUT_SECONDS = 120.0


def classify_frame(chunk: np.ndarray, asr_engine_obj) -> bool:
    """判断单帧是否为语音（能量门 + ASR 轻量静音检测）。"""
    if chunk is None or len(chunk) == 0:
        return False
    chunk_rms = float(np.sqrt(np.mean(chunk ** 2)))
    if chunk_rms <= LOUD_RMS_THRESHOLD:
        return False
    if asr_engine_obj is None:
        return True
    return not asr_engine_obj.is_silent(chunk, use_vad=False)


def should_emit_segment(
    state: int,
    silence_count: int,
    buffer_len: int,
    sample_rate: int,
    max_segment_seconds: float,
    silence_threshold: int = SILENCE_THRESHOLD_FRAMES,
    *,
    silence_samples: int | None = None,
) -> bool:
    """判断当前帧后是否应该触发 ASR 识别。"""
    if state != STATE_SPEECH:
        return False
    silence_reached = (
        silence_samples >= int(sample_rate * SILENCE_THRESHOLD_SECONDS)
        if silence_samples is not None
        else silence_count >= silence_threshold
    )
    if silence_reached:
        return True
    max_buffer = int(sample_rate * max_segment_seconds)
    return buffer_len >= max_buffer


class SeqCounter:
    """单调递增 seq 分配器,用于 transcribing/ASR 结果配对。"""

    def __init__(self) -> None:
        self._n = 0
        self._pending: int | None = None

    def next(self) -> int:
        self._n += 1
        self._pending = self._n
        return self._n

    def consume_pending(self) -> int:
        if self._pending is None:
            return 0
        v = self._pending
        self._pending = None
        return v

    @property
    def current(self) -> int:
        return self._pending or 0


def should_push_transcribing(prev_state: int, new_state: int) -> bool:
    """仅在 SILENCE→SPEECH 状态切换时返回 True。"""
    return prev_state == STATE_SILENCE and new_state == STATE_SPEECH


def next_state(state: int, is_speech: bool) -> int:
    """状态机推进: SILENCE ↔ SPEECH。"""
    if state == STATE_SILENCE and is_speech:
        return STATE_SPEECH
    return state


def _strip_filler_words(text: str) -> str:
    """删除独立位置的填充词/语气词,提升实时字幕可读性。"""
    if not text:
        return text
    out = text
    for pattern in _FILLER_PATTERNS:
        out = re.sub(pattern, "", out)
    out = re.sub(r"[,，]{2,}", ",", out)
    out = re.sub(r"[ \t]+", " ", out)
    out = re.sub(r"^\s*[,，]\s*", "", out)
    out = re.sub(r"[,，]\s*$", "", out)
    return out.strip()


def _offset_words(words, offset: float):
    """把 segment 内相对 words 时间戳偏移到会话时间轴。"""
    if not words:
        return None
    shifted = []
    for item in words:
        if not isinstance(item, dict):
            continue
        copied = dict(item)
        try:
            copied["start"] = float(copied.get("start", 0)) + offset
            copied["end"] = float(copied.get("end", 0)) + offset
        except (TypeError, ValueError):
            pass
        shifted.append(copied)
    return shifted or None


def _words_for_incremental_text(words, full_text: str, incremental_text: str):
    """仅在能精确证明 word 序列对应增量文本时保留时间戳。"""
    if not words or not incremental_text:
        return None
    if incremental_text == full_text:
        return words
    if not full_text.endswith(incremental_text):
        return None

    prefix = full_text[: -len(incremental_text)]
    consumed = ""
    for index, item in enumerate(words):
        if not isinstance(item, dict):
            return None
        token = item.get("text", item.get("word"))
        if not isinstance(token, str):
            return None
        consumed += token
        if consumed == prefix:
            suffix = words[index + 1 :]
            suffix_text = "".join(
                str(word.get("text", word.get("word", "")))
                for word in suffix
                if isinstance(word, dict)
            )
            return suffix if suffix and suffix_text == incremental_text else None
        if not prefix.startswith(consumed):
            return None
    return None


def _engine_device(engine: object) -> str:
    value = getattr(engine, "device", None)
    if value is None:
        value = getattr(engine, "_device", None)
    return str(value or "unknown").lower()


def can_run_engine_pair_in_parallel(asr: object, speaker: object) -> bool:
    """Parallelize only when adapters explicitly declare compatible devices."""
    asr_device = _engine_device(asr)
    speaker_device = _engine_device(speaker)
    if "unknown" in {asr_device, speaker_device}:
        return False
    if asr_device == "remote" or "cpu" in {asr_device, speaker_device}:
        return True
    return asr_device != speaker_device


async def _run_live_engines(engines: EngineSnapshot, audio_data: np.ndarray):
    """Run independent ASR and speaker providers without early slot release."""

    async def call_asr():
        try:
            return await engines.asr.run_asr(audio_data, use_preprocessing=True)
        except Exception as exc:
            return exc

    async def call_speaker():
        try:
            return await asyncio.to_thread(engines.speaker.extract_feat, audio_data)
        except Exception as exc:
            return exc

    if can_run_engine_pair_in_parallel(engines.asr, engines.speaker):
        return await asyncio.gather(call_asr(), call_speaker())
    return await call_asr(), await call_speaker()


def _current_asr_type() -> str:
    try:
        from engine.asr import get_asr_engine_info

        return str(get_asr_engine_info().get("type") or config.audio.asr_engine)
    except Exception:
        return config.audio.asr_engine


def _current_speaker_type() -> str:
    try:
        return str(get_engine_info().get("type") or config.speaker.engine_type)
    except Exception:
        return config.speaker.engine_type


def compute_skip_count(queue_size: int, threshold: int, keep_recent: int = 25) -> int:
    """队列满时,计算要跳过的旧帧数(保留最近 N 帧)。"""
    if queue_size <= threshold:
        return 0
    keep = max(1, min(keep_recent, queue_size))
    return queue_size - keep
