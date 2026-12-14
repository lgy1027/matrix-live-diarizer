"""WebSocket 实时音频流路由"""
import asyncio
import json
import time
import re
import numpy as np
import logging
import wave
from pathlib import Path
from fastapi import APIRouter, WebSocket

from app.config import config
from app.constants import SYSTEM_SPEAKER
from app.services import SessionContext
from app.runtime import EngineSnapshot
from app.services.realtime_auth import authenticate_websocket, ws_revalidate
from app.services.live_pipeline import (
    DEFERRED_PROCESSOR_TIMEOUT_SECONDS,
    LOUD_RMS_THRESHOLD,
    PROCESSOR_DRAIN_TIMEOUT_SECONDS,
    SILENCE_THRESHOLD_FRAMES,
    SILENCE_THRESHOLD_SECONDS,
    STATE_SILENCE,
    STATE_SPEECH,
    SeqCounter,
    _FILLER_PATTERNS,
    _current_asr_type,
    _current_speaker_type,
    _engine_device,
    _offset_words,
    _run_live_engines,
    _strip_filler_words,
    _words_for_incremental_text,
    can_run_engine_pair_in_parallel,
    classify_frame,
    compute_skip_count,
    next_state,
    should_emit_segment,
    should_push_transcribing,
)

__all__ = [
    "router",
    "validate_client_id",
    "DEFERRED_PROCESSOR_TIMEOUT_SECONDS",
    "LOUD_RMS_THRESHOLD",
    "PROCESSOR_DRAIN_TIMEOUT_SECONDS",
    "SILENCE_THRESHOLD_FRAMES",
    "SILENCE_THRESHOLD_SECONDS",
    "STATE_SILENCE",
    "STATE_SPEECH",
    "SeqCounter",
    "_FILLER_PATTERNS",
    "_current_asr_type",
    "_current_speaker_type",
    "_engine_device",
    "_offset_words",
    "_run_live_engines",
    "_strip_filler_words",
    "_words_for_incremental_text",
    "can_run_engine_pair_in_parallel",
    "classify_frame",
    "compute_skip_count",
    "next_state",
    "should_emit_segment",
    "should_push_transcribing",
]

logger = logging.getLogger("Matrix_Core")

router = APIRouter()

# client_id 验证：只允许字母、数字、下划线，最长 64 字符
CLIENT_ID_PATTERN = re.compile(r'^[a-zA-Z0-9_]{1,64}$')


def validate_client_id(client_id: str) -> str:
    """验证并清理 client_id，防止日志注入"""
    if not client_id:
        return "anonymous"
    # 移除换行符，防止日志注入
    safe_id = client_id.replace('\n', '').replace('\r', '')[:64]
    if not CLIENT_ID_PATTERN.match(safe_id):
        safe_id = re.sub(r'[^a-zA-Z0-9_]', '_', safe_id)[:64] or "anonymous"
    return safe_id


def _runtime_for(websocket: WebSocket):
    app = getattr(websocket, "app", None)
    state = getattr(app, "state", None)
    return getattr(state, "runtime", None)


def _engine_snapshot(websocket: WebSocket) -> EngineSnapshot:
    snapshot = getattr(websocket, "_engine_snapshot", None)
    if snapshot is not None:
        return snapshot
    runtime = _runtime_for(websocket)
    if runtime is None:
        raise RuntimeError("Application runtime is not initialized")
    snapshot = runtime.snapshot()
    websocket._engine_snapshot = snapshot
    return snapshot


def check_engines(websocket: WebSocket):
    """检查引擎是否已初始化"""
    runtime = _runtime_for(websocket)
    if runtime is None or runtime.asr is None or runtime.speaker is None:
        raise RuntimeError("Application runtime is not initialized")


async def _ensure_live_meeting(
    websocket: WebSocket, client_id: str, *, notify: bool = True
) -> str:
    meeting_id = getattr(websocket, "_meeting_id", None)
    if meeting_id:
        return meeting_id
    lock = getattr(websocket, "_meeting_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        websocket._meeting_lock = lock
    async with lock:
        meeting_id = getattr(websocket, "_meeting_id", None)
        if meeting_id:
            return meeting_id
        default_title = f"实时记录-{time.strftime('%H%M%S')}"
        meeting_id = await asyncio.to_thread(
            websocket.app.state.meeting_repo.create,
            source="live",
            title=default_title,
            processing_mode="quick",
            status="processing",
        )
        websocket._meeting_id = meeting_id
    if notify:
        await websocket.send_json(
            {"type": "meeting", "meeting_id": meeting_id, "title": default_title}
        )
    logger.info("[WS] %s 创建实时会议: %s", client_id, meeting_id)
    return meeting_id


def _open_wave_writer(audio_path: Path, sample_rate: int):
    audio_path.parent.mkdir(parents=True, exist_ok=True)
    writer = wave.open(str(audio_path), "wb")
    writer.setnchannels(1)
    writer.setsampwidth(2)
    writer.setframerate(sample_rate)
    return writer


async def _append_live_audio(
    websocket: WebSocket, client_id: str, pcm_bytes: bytes
) -> None:
    if len(pcm_bytes) % 2 != 0:
        pcm_bytes = pcm_bytes[:-1]
    if not pcm_bytes:
        return
    max_samples = config.audio.upload_max_duration * config.audio.sample_rate
    samples_seen = getattr(websocket, "_received_audio_samples", 0)
    incoming_samples = len(pcm_bytes) // 2
    if isinstance(samples_seen, int) and (samples_seen + incoming_samples) > max_samples:
        if not getattr(websocket, "_live_audio_capped", False):
            logger.warning(
                "[WS] %s 实时录音超过 %ds 上限,停止写盘",
                client_id, config.audio.upload_max_duration,
            )
            websocket._live_audio_capped = True
        return
    meeting_id = await _ensure_live_meeting(websocket, client_id)
    writer = getattr(websocket, "_audio_writer", None)
    if writer is None:
        live_dir = Path(config.storage.media_dir).resolve() / "live"
        audio_path = live_dir / f"{meeting_id}.wav"
        writer = await asyncio.to_thread(
            _open_wave_writer, audio_path, config.audio.sample_rate
        )
        websocket._audio_writer = writer
        websocket._audio_path = str(audio_path)
        await asyncio.to_thread(
            websocket.app.state.meeting_repo.update,
            meeting_id,
            audio_path=str(audio_path),
        )
    await asyncio.to_thread(writer.writeframesraw, pcm_bytes)


def _close_live_audio(websocket: WebSocket) -> None:
    writer = getattr(websocket, "_audio_writer", None)
    if writer is not None:
        writer.close()
        websocket._audio_writer = None


def _make_audio_queue_item(websocket: WebSocket, pcm_bytes: bytes) -> tuple[int, bytes]:
    """为音频帧附加完整录音中的绝对 sample offset。

    WebSocket 二进制协议仍然只接收 PCM bytes；offset 仅存在于服务端队列中。
    因此即使有界队列丢弃旧帧，后续帧的时间也不会被压缩。
    """
    current_offset = getattr(websocket, "_received_audio_samples", 0)
    sample_offset = current_offset if isinstance(current_offset, int) else 0
    websocket._received_audio_samples = sample_offset + len(pcm_bytes) // 2
    return sample_offset, pcm_bytes


def _unpack_audio_queue_item(item, fallback_offset: int) -> tuple[int, bytes]:
    """读取带 offset 的新队列条目，并兼容内部测试/旧调用直接传 bytes。"""
    if (
        isinstance(item, tuple)
        and len(item) == 2
        and isinstance(item[0], int)
        and isinstance(item[1], bytes)
    ):
        return item
    return fallback_offset, item


async def queue_monitor(queue: asyncio.Queue, client_id: str, stop_event: asyncio.Event):
    """队列监控：定期打印队列状态"""
    try:
        monitor_interval = config.audio.queue_monitor_interval
    except (AttributeError, TypeError) as e:
        logger.error(f"[QUEUE_MONITOR] 配置加载失败: {e}")
        return
    
    while not stop_event.is_set():
        await asyncio.sleep(monitor_interval)
        if not stop_event.is_set():
            size = queue.qsize()
            if size > 0:
                logger.info(f"[QUEUE] {client_id} size={size}/{queue.maxsize}")


async def _emit_partial_preview(
    websocket: WebSocket,
    engines: EngineSnapshot,
    audio_data: np.ndarray,
    seq: int,
    stop_event: asyncio.Event,
) -> None:
    """Run lightweight ASR-only partial preview without blocking frame intake."""
    if not seq or stop_event.is_set() or len(audio_data) < 1600:
        return
    runtime = _runtime_for(websocket)
    if runtime is None:
        return
    try:
        async with runtime.inference.live():
            if stop_event.is_set():
                return
            seq_counter = getattr(websocket, "_seq_counter", None)
            if seq_counter is not None and getattr(seq_counter, "current", 0) != seq:
                return
            asr_task = asyncio.create_task(
                engines.asr.run_asr(audio_data, use_preprocessing=False)
            )
            try:
                asr_result = await asyncio.shield(asr_task)
            except asyncio.CancelledError:
                await asr_task
                raise
        from engine.asr.contracts import normalize_asr_result

        norm = normalize_asr_result(asr_result, audio_duration=len(audio_data) / 16000.0)
        text = _strip_filler_words((norm.get("text") or "").strip())
        if not text or stop_event.is_set():
            return
        seq_counter = getattr(websocket, "_seq_counter", None)
        if seq_counter is not None and getattr(seq_counter, "current", 0) != seq:
            return
        await websocket.send_json({"type": "partial", "seq": seq, "text": text})
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug("[PARTIAL] 局部预览跳过", exc_info=True)


async def audio_processor(
    websocket: WebSocket,
    queue: asyncio.Queue,
    client_id: str,
    stop_event: asyncio.Event
):
    """音频处理协程：基于语音活动检测的动态分段
    
    策略：
    - 语音活跃时：持续累积音频
    - 语音结束时（检测到静音）：触发 ASR 识别
    - 缓冲区达到上限：强制识别（保留部分上下文）
    """
    engines = _engine_snapshot(websocket)

    # 检查配置
    try:
        sample_rate = config.audio.sample_rate
        skip_frame_threshold = config.audio.skip_frame_threshold
        timeout_seconds = config.audio.timeout_seconds
        # 新增：语音段最大长度（秒）
        max_segment_seconds = getattr(config.audio, 'max_segment_seconds', 5)
    except (AttributeError, TypeError) as e:
        logger.error(f"[PROCESSOR] 配置加载失败: {e}")
        stop_event.set()
        return
    
    ctx = SessionContext(client_id)
    
    # 语音活动状态机
    state = STATE_SILENCE

    # 语音累积缓冲区 (O(1) list append, emit 时一次性 concatenate)
    speech_chunks: list[np.ndarray] = []
    speech_samples = 0

    # 静音帧计数（用于判断语音结束）
    silence_frame_count = 0
    silence_sample_count = 0

    # 超时追踪
    last_active_time = time.time()
    
    # 统计信息
    total_frames = 0
    skipped_frames = 0
    samples_seen = 0
    speech_start_sample = 0
    last_processed_end_sample = None
    last_partial_samples = 0
    partial_task: asyncio.Task | None = None

    segment_queue: asyncio.Queue = asyncio.Queue()

    async def _segment_worker() -> None:
        while True:
            item = await segment_queue.get()
            if item is None:
                segment_queue.task_done()
                break
            speech_buf, seg_start, reset_after = item
            try:
                await _process_speech_segment(
                    websocket,
                    ctx,
                    speech_buf,
                    client_id,
                    sample_rate,
                    segment_start_time=seg_start,
                )
                if reset_after == "full":
                    ctx.last_full_text = ""
                    engines.speaker.reset_buffer(
                        getattr(websocket, "_speaker_scope", client_id)
                    )
                    logger.info(f"[RESET] {client_id} 语义重置（语音段结束）")
                elif reset_after == "speaker_only":
                    engines.speaker.reset_buffer(
                        getattr(websocket, "_speaker_scope", client_id)
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[PROCESSOR] 后台段处理失败: {exc}")
            finally:
                segment_queue.task_done()

    def _cancel_partial() -> None:
        nonlocal partial_task
        if partial_task is not None and not partial_task.done():
            partial_task.cancel()
        partial_task = None

    def _enqueue_segment(
        speech_buf: np.ndarray, seg_start: float, reset_after: str = "none"
    ) -> None:
        _cancel_partial()
        segment_queue.put_nowait((speech_buf, seg_start, reset_after))

    segment_worker_task = asyncio.create_task(_segment_worker())

    # Once receiving stops, drain every frame the server already accepted.
    while not stop_event.is_set() or not queue.empty():
        # drain(接收停止后清余量)跳帧。当前默认配置 queue_size=8 < keep_recent=25,
        # compute_skip_count 恒返 0(逐帧处理剩余,不丢)—— drain 时全保留是合理的
        # (停止后无新帧,积压已停)。实时防积压靠 enqueue 端 QueueFull 丢最旧帧。
        # 若调大 AUDIO_QUEUE_SIZE 超过 keep_recent,此处会在 drain 时跳帧保最近。
        queue_size = queue.qsize()
        frames_to_skip = compute_skip_count(queue_size, skip_frame_threshold)
        for _ in range(frames_to_skip):
            try:
                queue.get_nowait()
                skipped_frames += 1
            except asyncio.QueueEmpty:
                break
        
        # 获取数据
        try:
            item = await asyncio.wait_for(queue.get(), timeout=0.1 if stop_event.is_set() else 1.0)
        except asyncio.TimeoutError:
            # 超时且有待处理的语音，强制识别
            if speech_samples > 0:
                speech_buffer = np.concatenate(speech_chunks) if speech_chunks else np.array([], dtype=np.float32)
                _enqueue_segment(speech_buffer, speech_start_sample / sample_rate, "speaker_only")
                speech_chunks = []
                speech_samples = 0
                last_partial_samples = 0
                state = STATE_SILENCE
                silence_frame_count = 0
                silence_sample_count = 0
            if stop_event.is_set() and queue.empty():
                break
            continue
        except asyncio.CancelledError:
            break
        
        total_frames += 1

        # 转换音频格式。新队列条目携带完整已保存音频中的绝对 offset；
        # fallback 只用于兼容直接向处理器传 bytes 的内部调用。
        chunk_start_sample, data = _unpack_audio_queue_item(item, samples_seen)
        # int16 PCM 要求偶数字节;反代截断/恶意客户端可能发奇数长度。
        # 截断到最近的偶数边界,避免 frombuffer 抛 ValueError 杀死 processor。
        if len(data) % 2 != 0:
            data = data[:-1]
        if not data:
            continue
        try:
            chunk = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
        except ValueError:
            logger.warning("[WS] 收到无法解码的音频帧长度 %d,丢帧", len(data))
            continue
        chunk_end_sample = chunk_start_sample + len(chunk)
        samples_seen = max(samples_seen, chunk_end_sample)

        # 队列降载会造成绝对时间轴上的缺口。不能把缺口两侧的语音拼成连续
        # buffer，否则后续段的开始时间和保存的完整 WAV 会错位。
        if (
            last_processed_end_sample is not None
            and chunk_start_sample > last_processed_end_sample
        ):
            if state == STATE_SPEECH and speech_samples > sample_rate * 0.1:
                speech_buffer = np.concatenate(speech_chunks) if speech_chunks else np.array([], dtype=np.float32)
                _enqueue_segment(speech_buffer, speech_start_sample / sample_rate, "full")
            else:
                _enqueue_segment(np.array([], dtype=np.float32), 0.0, "full")
            state = STATE_SILENCE
            speech_chunks = []
            speech_samples = 0
            last_partial_samples = 0
            silence_frame_count = 0
            silence_sample_count = 0
        last_processed_end_sample = chunk_end_sample

        # 调用纯函数 classify_frame(单帧 VAD 判定)
        is_speech_chunk = classify_frame(chunk, engines.asr)

        # 状态机处理
        if state == STATE_SILENCE:
            if is_speech_chunk:
                # 持续语音：累积
                state = STATE_SPEECH
                speech_chunks = [chunk.copy()]
                speech_samples = len(chunk)
                last_partial_samples = 0
                speech_start_sample = chunk_start_sample
                silence_frame_count = 0
                silence_sample_count = 0
                logger.debug(f"[PROCESSOR] {client_id} 语音开始")
                # 推 transcribing 占位消息(纯函数判定: 仅 SILENCE→SPEECH 触发)
                if should_push_transcribing(STATE_SILENCE, state):
                    if not hasattr(websocket, "_seq_counter"):
                        websocket._seq_counter = SeqCounter()
                    seq = websocket._seq_counter.next()
                    try:
                        await websocket.send_json({"type": "transcribing", "seq": seq})
                    except Exception as e:
                        logger.debug(f"[PROCESSOR] 推 transcribing 失败: {e}")
            else:
                # 持续静音
                silence_frame_count += 1
                silence_sample_count += len(chunk)
                
                # 超时断开
                if time.time() - last_active_time > timeout_seconds:
                    logger.warning(f"[TIMEOUT] {client_id} 超时断开")
                    try:
                        await websocket.send_json({
                            "speaker": SYSTEM_SPEAKER, 
                            "text": "LINK_IDLE_TIMEOUT"
                        })
                    except Exception:
                        pass
                    stop_event.set()
                    break
        
        elif state == STATE_SPEECH:
            if is_speech_chunk:
                # 持续语音：累积 (O(1) list append, emit 时一次性拼接)
                speech_chunks.append(chunk)
                speech_samples += len(chunk)
                silence_frame_count = 0
                silence_sample_count = 0
                last_active_time = time.time()

                # 缓冲区达到上限：强制识别
                if should_emit_segment(
                    state, silence_frame_count, speech_samples,
                    sample_rate, max_segment_seconds,
                    silence_samples=silence_sample_count,
                ):
                    logger.debug(f"[PROCESSOR] {client_id} 达到上限，强制识别")
                    speech_buffer = np.concatenate(speech_chunks) if speech_chunks else np.array([], dtype=np.float32)
                    _enqueue_segment(speech_buffer, speech_start_sample / sample_rate, "none")
                    keep_samples = int(sample_rate * 0.5)
                    if len(speech_buffer) > keep_samples:
                        tail = speech_buffer[-keep_samples:]
                        speech_chunks = [tail]
                        speech_samples = len(tail)
                    else:
                        speech_chunks = []
                        speech_samples = 0
                    last_partial_samples = speech_samples
                    speech_start_sample = max(chunk_end_sample - speech_samples, 0)
                elif (
                    _runtime_for(websocket) is not None
                    and _engine_device(engines.asr) != "remote"
                    and speech_samples >= int(sample_rate * 1.1)
                    and (speech_samples - last_partial_samples) >= int(sample_rate * 0.9)
                    and segment_queue.empty()
                    and (partial_task is None or partial_task.done())
                ):
                    last_partial_samples = speech_samples
                    seq_counter = getattr(websocket, "_seq_counter", None)
                    seq = getattr(seq_counter, "current", 0) if seq_counter is not None else 0
                    if seq:
                        snapshot = np.concatenate(speech_chunks)
                        partial_task = asyncio.create_task(
                            _emit_partial_preview(websocket, engines, snapshot, seq, stop_event)
                        )

            else:
                # 语音中检测到静音帧
                # 静音帧只计数,不累积进 speech_buffer。之前混入静音帧后,
                # ASR 在短音频(0.5-1s)上常识别空。
                silence_frame_count += 1
                silence_sample_count += len(chunk)

                # 连续静音帧达到阈值：语音结束
                if should_emit_segment(
                    state, silence_frame_count, speech_samples,
                    sample_rate, max_segment_seconds,
                    silence_samples=silence_sample_count,
                ):
                    logger.debug(f"[PROCESSOR] {client_id} 语音结束，开始识别")
                    
                    # 触发 ASR
                    if speech_samples > sample_rate * 0.1:  # 至少 0.1 秒
                        speech_buffer = np.concatenate(speech_chunks) if speech_chunks else np.array([], dtype=np.float32)
                        _enqueue_segment(speech_buffer, speech_start_sample / sample_rate, "full")
                    else:
                        _enqueue_segment(np.array([], dtype=np.float32), 0.0, "full")
                    
                    # 重置状态
                    state = STATE_SILENCE
                    speech_chunks = []
                    speech_samples = 0
                    last_partial_samples = 0
                    silence_frame_count = 0
                    silence_sample_count = 0

    if partial_task is not None and not partial_task.done():
        partial_task.cancel()
        try:
            await partial_task
        except (asyncio.CancelledError, Exception):
            pass

    # 退出前 flush 残余 buffer,避免短音频(<1.5s)在 close 时被丢。
    # 触发条件:仍处 SPEECH(累积了语音但没等到静音阈值)或 buffer 非空。
    if state == STATE_SPEECH and speech_samples > sample_rate * 0.1:
        logger.debug(f"[PROCESSOR] {client_id} 退出前 flush 残余 buffer ({speech_samples/sample_rate:.2f}s)")
        speech_buffer = np.concatenate(speech_chunks) if speech_chunks else np.array([], dtype=np.float32)
        _enqueue_segment(speech_buffer, speech_start_sample / sample_rate, "none")

    segment_queue.put_nowait(None)
    try:
        await segment_worker_task
    except Exception as e:
        logger.warning(f"[PROCESSOR] flush 失败: {e}")

    # 打印统计
    if total_frames > 0:
        skip_rate = skipped_frames / total_frames * 100
        logger.info(f"[STATS] {client_id} frames={total_frames}, skipped={skipped_frames} ({skip_rate:.1f}%)")


async def _match_live_person_hint(
    websocket: WebSocket,
    speaker_engine: object,
    spk_id: str,
    embedding: np.ndarray,
    audio_duration: float,
) -> tuple[str | None, str | None, str | None]:
    """Match a live speaker cluster against enrolled people with 15s cache."""
    people_repo = getattr(websocket.app.state, "people_repo", None)
    if people_repo is None or not hasattr(people_repo, "matching_samples"):
        return None, None, None
    try:
        from app.services.voice_matcher import classify_person_match
        from engine.speaker.speaker_factory import embedding_model_id

        vec = np.asarray(embedding, dtype=np.float32).reshape(-1)
        if not vec.size:
            return None, None, None
        model_id = embedding_model_id(speaker_engine, int(vec.size))
        now = time.monotonic()
        cache = getattr(websocket, "_live_people_cache", None)
        if not cache or cache.get("model_id") != model_id or (now - cache["ts"]) > 15.0:
            samples = await asyncio.to_thread(
                people_repo.matching_samples, model_id, int(vec.size)
            )
            people_rows = (
                await asyncio.to_thread(people_repo.list)
                if hasattr(people_repo, "list")
                else []
            )
            names = {row["id"]: row["name"] for row in people_rows if row.get("id")}
            cache = {"ts": now, "model_id": model_id, "samples": samples, "names": names}
            websocket._live_people_cache = cache
        if not cache["samples"]:
            return None, None, None

        durations = getattr(websocket, "_live_spk_durations", None)
        if durations is None:
            durations = {}
            websocket._live_spk_durations = durations
        durations[spk_id] = durations.get(spk_id, 0.0) + audio_duration

        # AOSC-inspired Top-K Representative Speaker Cache (max 8 longest/cleanest frames per speaker)
        rep_cache = getattr(websocket, "_live_spk_rep_cache", None)
        if rep_cache is None:
            rep_cache = {}
            websocket._live_spk_rep_cache = rep_cache
        v_norm = float(np.linalg.norm(vec))
        if v_norm > 1e-8 and np.isfinite(vec).all():
            unit_vec = vec / v_norm
            weight = max(0.5, min(float(audio_duration), 10.0))
            entries = rep_cache.setdefault(spk_id, [])
            entries.append((unit_vec, weight))
            if len(entries) > 8:
                entries.sort(key=lambda item: item[1], reverse=True)
                del entries[8:]
        entries = rep_cache.get(spk_id) or []
        if entries:
            ws = np.array([w for _, w in entries], dtype=np.float32)
            blended = np.average(np.stack([v for v, _ in entries]), axis=0, weights=ws)
            b_norm = float(np.linalg.norm(blended))
            query_vec = blended / b_norm if b_norm > 1e-8 else vec
        else:
            query_vec = vec

        if durations[spk_id] < 1.5:
            return None, None, None

        threshold, margin = config.speaker.person_match_policy(model_id)
        auto_threshold, auto_margin = config.speaker.person_auto_match_policy(model_id)
        decision = classify_person_match(
            query_vec,
            cache["samples"],
            model_id=model_id,
            speech_duration=durations[spk_id],
            suggestion_threshold=threshold,
            suggestion_margin=margin,
            auto_threshold=auto_threshold,
            auto_margin=auto_margin,
        )
        if decision.person_id:
            return (
                decision.person_id,
                cache["names"].get(decision.person_id),
                decision.status,
            )
    except Exception:
        logger.debug("[WS] 实时人物声纹提示跳过", exc_info=True)
    return None, None, None


async def _process_speech_segment(
    websocket: WebSocket,
    ctx: SessionContext,
    audio_data: np.ndarray,
    client_id: str,
    sample_rate: int = 16000,
    segment_start_time: float = 0.0,
):
    """处理一个语音段"""
    if len(audio_data) < 1600:  # 至少 0.1 秒
        return
    
    # 计算音频时长
    audio_duration = len(audio_data) / sample_rate
    segment_end_time = segment_start_time + audio_duration
    
    engines = _engine_snapshot(websocket)
    runtime = _runtime_for(websocket)
    inference_slot = runtime.inference.live()

    # Cancellation of asyncio.to_thread does not stop its worker. Shield the
    # pair and wait for it before releasing the inference slot so a subsequent
    # job cannot run over a still-active model call.
    async with inference_slot:
        inference_task = asyncio.create_task(_run_live_engines(engines, audio_data))
        try:
            asr_result, emb_result = await asyncio.shield(inference_task)
        except asyncio.CancelledError:
            await inference_task
            raise

    if isinstance(asr_result, Exception):
        logger.error("[ASR ERROR] %s", asr_result)
        return
    from engine.asr.contracts import normalize_asr_result

    asr_result = normalize_asr_result(asr_result, audio_duration=audio_duration)
    if not asr_result["is_final"]:
        logger.debug("[ASR] 忽略 non-final 结果；当前协议只持久化 finalized utterance")
        return

    # run_asr 现在返回 dict {text, words}
    full_text = asr_result["text"]
    seg_words = asr_result["words"]

    # Bug-fix: Qwen3-ASR 对 < 0.5s 短音频返回空(模型没足够上下文),
    # 用户"一直在说话"但每段 VAD 切到 0.13s 时全返空 → 前端没字幕
    # 改成 < 0.5s 直接跳过 ASR,等累积够长再识别(用户感受延迟略增,但每段都能稳定识别)
    if audio_duration < 0.5 and not (full_text and full_text.strip()):
        return

    embedding = None
    if isinstance(emb_result, Exception):
        logger.warning("[SPEAKER ERROR] 声纹不可用，转写降级为匿名: %s", emb_result)
    elif isinstance(emb_result, tuple) and len(emb_result) == 2:
        embedding = emb_result[0]
    else:
        logger.warning("[ENGINE CONTRACT] 声纹返回无效，转写降级为匿名")

    # 处理识别结果
    if full_text and full_text.strip():
        # 调用 compare_and_identify，传递音频时长
        # SessionContext 无 session_title 属性,用 client_id 当默认名
        meeting_id = await _ensure_live_meeting(websocket, client_id)
        speaker_scope = meeting_id
        websocket._speaker_scope = speaker_scope
        _default_name = "Speaker"
        # compare_and_identify 现在返回 (spk_id, score) — 把置信度也透出给前端做可视化
        spk_id, spk_score = "Spk_unknown", 0.0
        dual_role = getattr(websocket, "_last_dual_channel_role", None)
        if dual_role == "local_mic":
            spk_id, spk_score = "Spk_local_mic", 0.99
        elif embedding is not None:
            try:
                # 包 to_thread:ChromaDB + numpy 同步操作不阻塞 event loop,
                # 避免多路 live 并发时 collection 写使其他路的 query 排队卡顿。
                spk_id, spk_score = await asyncio.to_thread(
                    engines.speaker.compare_and_identify,
                    embedding,
                    speaker_scope,
                    audio_duration,
                    default_name=_default_name,
                )
            except Exception as exc:
                logger.warning("[SPEAKER ERROR] 聚类失败，转写降级为匿名: %s", exc)
        incr_text = ctx.get_incremental_text(full_text)
        incremental_words = _words_for_incremental_text(
            seg_words, full_text, incr_text
        )
        absolute_words = (
            incremental_words
            if asr_result["timestamp_origin"] == "stream"
            else _offset_words(incremental_words, segment_start_time)
        )
        result_start = segment_start_time
        result_end = segment_end_time
        if absolute_words:
            result_start = min(float(word["start"]) for word in absolute_words)
            result_end = max(float(word["end"]) for word in absolute_words)
        elif asr_result["segments"]:
            native_start = min(
                float(segment["start"]) for segment in asr_result["segments"]
            )
            native_end = max(
                float(segment["end"]) for segment in asr_result["segments"]
            )
            if asr_result["timestamp_origin"] == "stream":
                result_start, result_end = native_start, native_end
            else:
                result_start = segment_start_time + native_start
                result_end = segment_start_time + native_end

        # Persist before notifying the client.  A successful WebSocket message
        # must mean the finalized segment is already durable; otherwise users
        # can see text that disappears after refresh when SQLite is contended.
        if incr_text:
            try:
                await asyncio.to_thread(
                    websocket.app.state.meeting_repo.append_live_segment,
                    meeting_id,
                    text=incr_text,
                    start_time=result_start,
                    end_time=result_end,
                    speaker_label=spk_id,
                    confidence=spk_score,
                    words=absolute_words,
                )
            except Exception as e:
                logger.warning(f"[WS] 实时会议存档失败: {e}")
                return

            try:
                # ASR 结果带 seq,与前面推的 transcribing 占位(seq=N)配对
                seq_counter = getattr(websocket, "_seq_counter", None)
                seq = seq_counter.consume_pending() if seq_counter else 0
                msg = {
                    "speaker": spk_id,
                    "score": round(spk_score, 4),
                    "text": incr_text,
                    "time": time.strftime("%H:%M:%S"),
                    "seq": seq,
                    "start": result_start,
                    "end": result_end,
                    "timebase": "meeting",
                    "is_final": True,
                    "speaker_state": (
                        "unknown" if spk_id == "Spk_unknown" else "provisional"
                    ),
                }
                if embedding is not None and spk_id != "Spk_unknown":
                    pid, pname, pstatus = await _match_live_person_hint(
                        websocket, engines.speaker, spk_id, embedding, audio_duration
                    )
                    if pid:
                        msg["suggested_person_id"] = pid
                        if pname:
                            msg["person_name"] = pname
                        if pstatus == "auto_matched":
                            msg["speaker_state"] = "final"
                if incremental_words:
                    msg["words"] = absolute_words
                await websocket.send_json(msg)
                logger.debug(
                    "[%s] segment emitted spk=%s len=%d seq=%s",
                    client_id, spk_id, len(incr_text), seq,
                )
            except Exception as e:
                logger.debug(f"[PROCESSOR] 发送结果失败: {e}")


async def _finalize_live_session(websocket: WebSocket, client_id: str) -> None:
    """Finalize persistence and speaker state after the processor owns no work."""
    meeting_id = getattr(websocket, "_meeting_id", None)
    if meeting_id:
        notification = {
            "type": "meeting_finalized",
            "meeting_id": meeting_id,
            "refinement_status": "ready",
        }
        try:
            meeting = await asyncio.to_thread(
                websocket.app.state.meeting_repo.get, meeting_id
            )
            audio_path = Path(meeting.get("audio_path") or "") if meeting else None
            capped = getattr(websocket, "_live_audio_capped", False)
            # 音频文件存在且未被写盘上限截断时,排队精修(高精度说话人分离 + 重转写)。
            # capped 时 WAV 只含前 upload_max_duration 部分,排队精修会用截断 WAV
            # 重新转写并 replace_generated_transcript(DELETE 旧 segment),会永久删除
            # 直播中累积的超限部分转写 → 走 finalize_live 保留完整直播转写,标 ready。
            if audio_path is not None and audio_path.is_file() and not capped:
                job_id, created = await asyncio.to_thread(
                    websocket.app.state.job_repo.enqueue_refinement,
                    meeting_id,
                    allow_live=True,
                )
                if created:
                    websocket.app.state.job_runner.notify()
                notification.update(job_id=job_id, refinement_status="queued")
            else:
                if capped:
                    notification["refinement_status"] = "capped"
                    logger.warning(
                        "[WS] %s 实时录音超过写盘上限,保留直播转写不排队精修"
                        "(防截断 WAV 覆盖转写)", meeting_id,
                    )
                    # truncated manifest 必须在 finalize_live 之前写,否则两步
                    # 之间崩溃会留下 ready 但无 truncated 标记的会议,reprocess
                    # 会用截断 WAV 重转写、删掉直播累积的完整转写。
                    manifest_written = False
                    try:
                        await asyncio.to_thread(
                            websocket.app.state.meeting_repo.update,
                            meeting_id,
                            processing_manifest_json=json.dumps({
                                "truncated": True,
                                "truncated_reason": (
                                    "live audio exceeded upload_max_duration; "
                                    "WAV contains only the first segment"
                                ),
                            }),
                        )
                        manifest_written = True
                    except Exception:
                        logger.warning(
                            "[WS] %s 写 truncated manifest 失败,删除截断 WAV 防 reprocess 覆盖转写",
                            meeting_id,
                        )
                        notification["refinement_status"] = "unavailable"
                        try:
                            if audio_path is not None and audio_path.is_file():
                                await asyncio.to_thread(
                                    audio_path.unlink, missing_ok=True
                                )
                            await asyncio.to_thread(
                                websocket.app.state.meeting_repo.update,
                                meeting_id,
                                audio_path=None,
                            )
                        except Exception:
                            logger.warning(
                                "[WS] %s 删除截断 WAV 失败,留 processing 待 recover",
                                meeting_id,
                            )
                    if manifest_written:
                        await asyncio.to_thread(
                            websocket.app.state.meeting_repo.finalize_live, meeting_id
                        )
                else:
                    await asyncio.to_thread(
                        websocket.app.state.meeting_repo.finalize_live, meeting_id
                    )
        except Exception as exc:
            logger.warning("[WS] 实时会议精修排队失败，保留实时文稿: %s", exc)
            try:
                await asyncio.to_thread(
                    websocket.app.state.meeting_repo.finalize_live, meeting_id
                )
            except Exception:
                logger.warning("[WS] %s finalize_live 失败,留 processing 待 recover", meeting_id)
            notification["refinement_status"] = "unavailable"
        try:
            await websocket.send_json(notification)
        except Exception:
            pass
    speaker_scope = getattr(websocket, "_speaker_scope", None)
    if speaker_scope:
        # finalize 不能因清理异常中断:cleanup_client 内部已 catch delete 异常,
        # 这里再加一层兜底,防 _engine_snapshot/speaker 访问偶发抛导致 finalize
        # 中断(后续 WS 流程崩在收尾)。
        try:
            await asyncio.to_thread(
                _engine_snapshot(websocket).speaker.cleanup_client, speaker_scope
            )
        except Exception:
            logger.warning("[WS] 清理说话人资源异常 %s", speaker_scope, exc_info=True)
    logger.info("[WS] 用户 %s 连接已释放", client_id)


async def _finish_deferred_processor(
    websocket: WebSocket, client_id: str, processor_task: asyncio.Task
) -> None:
    """Keep ownership of an uninterruptible model call without blocking WS close.

    shield 等 processor 完成(to_thread 模型调用无法取消),但加最终超时:
    超时后放弃等待,解除"推理死锁 → 槽永久占有 → 新 live 冻死"的活锁。
    超时仍触发 finalize(会议状态收尾),槽泄漏的极端情况由进程重启回收。
    """
    try:
        await asyncio.wait_for(
            asyncio.shield(processor_task),
            timeout=DEFERRED_PROCESSOR_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "[WS] %s deferred processor %.0fs 未完成,放弃等待(可能推理死锁,槽需重启回收)",
            client_id, DEFERRED_PROCESSOR_TIMEOUT_SECONDS,
        )
        # 看门狗:处理器未在超时内返回,to_thread 推理可能卡住、槽无法释放。
        # 标记 runtime 槽泄漏,/ready 将转 not_ready 提示运维重启,而非静默卡死。
        runtime = getattr(websocket.app.state, "runtime", None)
        if runtime is not None:
            runtime._slot_leaked = True
            logger.error(
                "[WS] %s 推理槽疑似泄漏,已标记 unhealthy,需重启服务回收",
                client_id,
            )
    except Exception:
        logger.warning("[WS] %s 后台 processor 异常", client_id, exc_info=True)
    finally:
        await _finalize_live_session(websocket, client_id)


def _track_background_task(websocket: WebSocket, task: asyncio.Task) -> None:
    tasks = getattr(websocket.app.state, "ws_background_tasks", None)
    if tasks is None:
        tasks = set()
        websocket.app.state.ws_background_tasks = tasks
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def _wait_for_processor(task: asyncio.Task, timeout: float) -> bool:
    """Return on deadline without cancelling an uninterruptible model owner."""
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        return True
    except asyncio.TimeoutError:
        return False


@router.websocket("/ws/v1/stream/{client_id}")
async def websocket_endpoint(websocket: WebSocket, client_id: str):
    """实时音频流 WebSocket 入口（队列优化版）
    
    简化版：不使用手动心跳，依赖 receive 超时检测连接状态
    """
    # 验证 client_id
    client_id = validate_client_id(client_id)
    
    # 检查引擎是否初始化
    try:
        check_engines(websocket)
    except RuntimeError as e:
        logger.error(f"[WS] {e}")
        await websocket.close(code=1011, reason=str(e))
        return
    
    _engine_snapshot(websocket)
    await websocket.accept()

    if not await authenticate_websocket(websocket, client_id):
        return

    # 创建有界队列
    try:
        queue = asyncio.Queue(maxsize=config.audio.queue_size)
    except (AttributeError, TypeError) as e:
        logger.error(f"[WS] 队列创建失败: {e}")
        await websocket.close(code=1011, reason="Config error")
        return

    # 停止信号
    stop_event = asyncio.Event()

    # 超时配置
    try:
        receive_timeout = config.audio.heartbeat_timeout + 5
    except (AttributeError, TypeError):
        receive_timeout = 35  # 默认值

    logger.info(f"[WS] 用户 {client_id} 已接入")

    # 创建协程任务
    processor_task = asyncio.create_task(
        audio_processor(websocket, queue, client_id, stop_event)
    )
    monitor_task = asyncio.create_task(
        queue_monitor(queue, client_id, stop_event)
    )

    try:
        # 接收循环（主协程）
        while not stop_event.is_set():
            # 周期复验凭证:logout/改密后踢掉盗号长连接(对齐 HTTP 每请求复验)
            if not await ws_revalidate(websocket):
                logger.info("[WS] %s 凭证已失效(logout/改密),断开长连接", client_id)
                try:
                    await websocket.close(code=4401, reason="凭证已失效")
                except Exception:
                    pass
                stop_event.set()
                break
            try:
                message = await asyncio.wait_for(
                    websocket.receive(),
                    timeout=receive_timeout
                )
            except asyncio.TimeoutError:
                logger.warning(f"[RECEIVER] {client_id} 接收超时，断开连接")
                stop_event.set()
                break

            msg_type = message.get("type")

            if msg_type == "websocket.receive":
                if message.get("text") is not None:
                    # 文本命令：{"action": "rename", "title": "..."}
                    try:
                        cmd = json.loads(message["text"])
                        if isinstance(cmd, dict) and cmd.get("action") == "audio_format":
                            ch = int(cmd.get("channels") or 1)
                            websocket._audio_channels = 2 if ch == 2 else 1
                            continue
                        if isinstance(cmd, dict) and cmd.get("action") == "stop":
                            logger.info(f"[RECEIVER] {client_id} 收到停止指令，开始排空尾音")
                            stop_event.set()
                            break
                        if isinstance(cmd, dict) and cmd.get("action") == "rename":
                            new_title = str(cmd.get("title") or "").strip()
                            meeting_id = await _ensure_live_meeting(
                                websocket, client_id, notify=False
                            )
                            if new_title:
                                await asyncio.to_thread(
                                    websocket.app.state.meeting_repo.update,
                                    meeting_id,
                                    title=new_title[:200],
                                )
                            else:
                                # 会议可能已被另一客户端删除,get 返 None
                                row = await asyncio.to_thread(
                                    websocket.app.state.meeting_repo.get, meeting_id
                                )
                                new_title = row["title"] if row else "未命名会议"
                            await websocket.send_json({
                                "type": "renamed", "title": new_title[:200],
                                "meeting_id": meeting_id,
                            })
                    except (json.JSONDecodeError, KeyError, AttributeError) as e:
                        logger.debug(f"[WS] 文本命令解析失败: {e}")
                    continue  # 跳过后续 bytes 处理

                if message.get("bytes") is not None:
                    data = message["bytes"]
                    if getattr(websocket, "_audio_channels", 1) == 2 and len(data) >= 4:
                        stereo = np.frombuffer(data[: (len(data) // 4) * 4], dtype=np.int16)
                        left = stereo[0::2].astype(np.float32)
                        right = stereo[1::2].astype(np.float32)
                        rms_l = float(np.sqrt(np.mean(left * left))) if left.size else 0.0
                        rms_r = float(np.sqrt(np.mean(right * right))) if right.size else 0.0
                        if rms_l > 120.0 and rms_l > rms_r * 1.8:
                            websocket._last_dual_channel_role = "local_mic"
                        elif rms_r > 120.0 and rms_r > rms_l * 1.8:
                            websocket._last_dual_channel_role = "remote_system"
                        data = ((left + right) * 0.5).clip(-32768, 32767).astype(np.int16).tobytes()
                    try:
                        await _append_live_audio(websocket, client_id, data)
                    except Exception as exc:
                        logger.warning("[WS] 实时音频保存失败: %s", exc)
                else:
                    continue

                # 尝试放入队列
                queue_item = _make_audio_queue_item(websocket, data)
                try:
                    queue.put_nowait(queue_item)
                except asyncio.QueueFull:
                    # 队列满，丢弃最旧的数据
                    try:
                        queue.get_nowait()
                        queue.put_nowait(queue_item)
                        logger.debug("[RECEIVER] 队列满，丢弃旧数据")
                    except asyncio.QueueEmpty:
                        pass
            
            elif msg_type == "websocket.disconnect":
                logger.info(f"[RECEIVER] {client_id} 客户端主动断开")
                stop_event.set()
                break
            
            elif msg_type == "websocket.close":
                logger.info(f"[RECEIVER] {client_id} 收到关闭消息")
                stop_event.set()
                break
    
    except Exception as e:
        logger.error(f"[WS ERROR] {client_id} {e}")
    
    finally:
        # 设置停止信号
        stop_event.set()

        # ASR can legitimately take longer than two seconds. A bounded graceful
        # drain is safer than cancelling a worker thread that keeps running.
        # CancelledError(进程关停命中 drain 窗口)是 BaseException,不被 except Exception
        # 捕获,会跳过后续清理 → 留下孤儿 WAV fd / Chroma 簇 / stuck meeting。
        # 显式捕获后执行强制收尾再 re-raise。
        deferred = False
        try:
            deferred = not await _wait_for_processor(
                processor_task, PROCESSOR_DRAIN_TIMEOUT_SECONDS
            )
            if deferred:
                logger.warning(
                    "[WS] %s processor 30s 内未退出；转为后台持有推理槽并延后 finalize",
                    client_id,
                )
        except asyncio.CancelledError:
            logger.warning("[WS] %s 关停中断清理, 强制收尾 live 资源", client_id)
            monitor_task.cancel()
            try:
                await monitor_task
            except (asyncio.CancelledError, Exception):
                pass
            _close_live_audio(websocket)
            try:
                await _finalize_live_session(websocket, client_id)
            except Exception as e:
                logger.warning("[WS] %s 强制 finalize 失败: %s", client_id, e)
            raise
        except Exception as e:
            logger.warning(f"[WS] {client_id} processor 异常: {e}")

        monitor_task.cancel()
        try:
            await monitor_task
        except asyncio.CancelledError:
            pass

        # The WAV writer is independent of model inference and can close now.
        _close_live_audio(websocket)
        if deferred:
            task = asyncio.create_task(
                _finish_deferred_processor(websocket, client_id, processor_task)
            )
            _track_background_task(websocket, task)
        else:
            await _finalize_live_session(websocket, client_id)
