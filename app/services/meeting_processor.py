"""One processing path for every uploaded recording."""
from __future__ import annotations

import asyncio
import logging
import math
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import numpy as np

from app.config import config
from app.services.audio_files import plan_audio_chunks, plan_time_chunks
from app.services.speaker_alignment import align_speakers_to_segments


logger = logging.getLogger("Matrix_MeetingProcessor")


def normalize_offline_asr_result(value: object, audio_duration: float) -> dict:
    """Offline jobs may only persist finalized provider hypotheses."""
    from engine.asr.contracts import normalize_asr_result

    result = normalize_asr_result(value, audio_duration=audio_duration)
    if not result["is_final"]:
        raise PermanentJobError(
            "ASR engine returned a non-final result for offline transcription"
        )
    return result


def merge_overlapping_text(previous: str, current: str, max_chars: int = 80) -> str:
    """Remove only an exact suffix/prefix overlap; never guess at fuzzy text."""
    previous = previous or ""
    current = current or ""
    limit = min(len(previous), len(current), max_chars)
    # range 终止于 1(不含),改为含 size=1 以去掉单字重叠(中文高频字"的/了/是"
    # 在 chunk 边界常出现)。单字去重有极小概率误删合法单字重复(如口吃"是是"),
    # 但 chunk 边界重叠区本就是衔接处,误删代价远低于不去重导致的整字重复。
    for size in range(limit, 0, -1):
        if previous[-size:] == current[:size]:
            return current[size:].lstrip()
    return current


class JobCancelled(Exception):
    pass


class PermanentJobError(RuntimeError):
    """A deterministic input/contract failure that automatic retry cannot fix."""


async def await_uninterruptible(awaitable):
    """Delay task cancellation until model work has actually left its worker.

    ``asyncio.to_thread`` and provider executors cannot stop their underlying
    thread when the awaiting coroutine is cancelled.  Letting cancellation
    unwind an inference-slot context at that point would make the same model
    available to another request (or close it during shutdown) while it is
    still in use.
    """
    task = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        except asyncio.CancelledError:
            # The child may implement real cancellation itself.  Either way it
            # has now stopped, so it is safe for the caller to release its slot.
            pass
        except Exception:
            # Cancellation is the externally visible outcome.  A provider
            # failure that happens while draining is still useful for logs but
            # must not turn shutdown into a retryable job failure.
            logger.debug("model work failed while draining cancellation", exc_info=True)
        raise


def _normalized_words(
    words: list[dict] | None,
    *,
    offset: float,
    lower: float,
    upper: float,
) -> list[dict] | None:
    if not words:
        return None
    output: list[dict] = []
    for word in words:
        text = str(word.get("text") or "")
        try:
            start = float(word.get("start", 0.0)) + offset
            end = float(word.get("end", word.get("start", 0.0))) + offset
        except (TypeError, ValueError):
            continue
        if not text or not math.isfinite(start) or not math.isfinite(end):
            continue
        start = min(upper, max(lower, start))
        end = min(upper, max(start, end))
        if end <= start:
            continue
        output.append({**word, "text": text, "start": start, "end": end})
    output.sort(key=lambda item: (item["start"], item["end"]))
    return output or None


def _text_from_words(words: list[dict], original: str = "") -> str:
    tokens = [str(word.get("text") or "") for word in words]
    if " " in original and all(not token.startswith(" ") for token in tokens):
        output = ""
        no_leading_space = set(",.!?;:%)]}，。！？；：、")
        for token in (item.strip() for item in tokens if item.strip()):
            if not output or token[0] in no_leading_space:
                output += token
            else:
                output += " " + token
        return output
    return "".join(tokens).strip()


def _trim_words_by_boundary(
    segment: dict, boundary: float, *, keep_before: bool
) -> dict | None:
    words = segment.get("words") or []
    if not words:
        return segment
    kept = [
        word for word in words
        if (((float(word["start"]) + float(word["end"])) / 2 <= boundary) == keep_before)
    ]
    if not kept:
        return None
    return {
        **segment,
        "text": _text_from_words(kept, str(segment.get("text") or "")),
        "start": float(kept[0]["start"]),
        "end": float(kept[-1]["end"]),
        "words": kept,
    }


def _remove_right_text_overlap(left_text: str, segment: dict) -> dict:
    """Trim an exact suffix/prefix overlap without desynchronizing words."""
    right_text = str(segment.get("text") or "")
    trimmed_text = merge_overlapping_text(left_text, right_text)
    removed = len(right_text) - len(trimmed_text)
    if removed <= 0:
        return segment
    words = segment.get("words") or []
    if not words:
        return {**segment, "text": trimmed_text}
    target = right_text[:removed].replace(" ", "")
    consumed = ""
    cut = 0
    for cut, word in enumerate(words, start=1):
        consumed += str(word.get("text") or "").replace(" ", "")
        if consumed == target:
            remaining = words[cut:]
            if not remaining:
                return {**segment, "text": "", "words": []}
            return {
                **segment,
                "text": _text_from_words(remaining, trimmed_text),
                "start": float(remaining[0]["start"]),
                "end": float(remaining[-1]["end"]),
                "words": remaining,
            }
        if not target.startswith(consumed):
            break
    # Token boundaries cannot prove the same removal. Preserve both views rather
    # than creating a text/words contradiction.
    return segment


def reconcile_chunk_boundary(
    previous: list[dict], current: list[dict], boundary: float
) -> tuple[list[dict], list[dict]]:
    """Give timestamped words on each side of an overlap one deterministic owner."""
    left: list[dict] = []
    for segment in previous:
        trimmed = _trim_words_by_boundary(segment, boundary, keep_before=True)
        if trimmed and str(trimmed.get("text") or "").strip():
            left.append(trimmed)
    right: list[dict] = []
    for segment in current:
        trimmed = _trim_words_by_boundary(segment, boundary, keep_before=False)
        if trimmed and str(trimmed.get("text") or "").strip():
            right.append(trimmed)
    if left and right:
        right[0] = _remove_right_text_overlap(left[-1]["text"], right[0])
        right = [item for item in right if str(item.get("text") or "").strip()]
    return left, right


def segments_from_asr_result(
    result: dict[str, Any], chunk_start: float, chunk_end: float
) -> list[dict]:
    """Convert one provider-neutral ASR result into absolute meeting time."""
    native_segments = result.get("segments") or []
    duration = max(0.0, chunk_end - chunk_start)
    origin = str(result.get("timestamp_origin") or "chunk")
    offset = 0.0 if origin == "stream" else chunk_start
    speaker_scope = str(result.get("speaker_scope") or "chunk")
    output: list[dict] = []
    for native in native_segments:
        text = str(native.get("text") or "").strip()
        if not text:
            continue
        try:
            local_start = float(native.get("start", 0.0))
            local_end = float(native.get("end", local_start))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(local_start) or not math.isfinite(local_end):
            continue
        if origin == "chunk":
            local_start = min(duration, max(0.0, local_start))
            local_end = min(duration, max(local_start, local_end))
        start = min(chunk_end, max(chunk_start, local_start + offset))
        end = min(chunk_end, max(start, local_end + offset))
        if end <= start:
            continue
        output.append({
            "start": start,
            "end": end,
            "text": text,
            "speaker": native.get("speaker") if speaker_scope == "stream" else None,
            "words": _normalized_words(
                native.get("words"), offset=offset, lower=start, upper=end
            ),
        })
    if output:
        return output

    text = str(result.get("text") or "").strip()
    if not text:
        return []
    words = _normalized_words(
        result.get("words"), offset=offset, lower=chunk_start, upper=chunk_end
    )
    if words:
        start = min(float(word["start"]) for word in words)
        end = max(float(word["end"]) for word in words)
    else:
        start, end = chunk_start, chunk_end
    return [{
        "start": start,
        "end": end,
        "text": text,
        "speaker": None,
        "words": words,
    }]


def _engine_provenance(engine: object) -> dict[str, str]:
    engine_type = str(getattr(engine, "kind", engine.__class__.__name__))
    model = getattr(engine, "_model_name", None)
    if not isinstance(model, str):
        model = getattr(engine, "model_id", None)
    result = {"engine": engine_type}
    if isinstance(model, str) and model:
        result["model"] = model
    return result


def _asr_provenance(engine: object) -> dict[str, str]:
    result = _engine_provenance(engine)
    try:
        from engine.asr.factory import get_asr_engine_info

        info = get_asr_engine_info(config.audio.asr_engine)
        result["engine"] = str(info.get("type") or config.audio.asr_engine)
        if info.get("model"):
            result["model"] = str(info["model"])
    except Exception:
        logger.debug("ASR provenance metadata unavailable", exc_info=True)
    return result


def _speaker_provenance(engine: object) -> dict[str, str]:
    result = _engine_provenance(engine)
    try:
        from engine.speaker.speaker_factory import embedding_model_id, engine_type_for

        result["engine"] = engine_type_for(engine) or result["engine"]
        result["model_id"] = embedding_model_id(engine)
    except Exception:
        logger.debug("Speaker provenance metadata unavailable", exc_info=True)
    return result


@dataclass
class MeetingProcessor:
    meeting_repo: object
    job_repo: object
    runtime: object
    people_repo: object | None = None
    event_bus: object | None = None

    async def __call__(self, job: dict) -> None:
        engines = self.runtime.snapshot()
        job_id = job["id"]
        meeting_id = job["meeting_id"]
        meeting = self.meeting_repo.get(meeting_id)
        if meeting is None:
            raise PermanentJobError("meeting not found")
        audio_path = meeting.get("audio_path")
        if not audio_path or not os.path.isfile(audio_path):
            raise PermanentJobError("meeting audio not found")

        await self._checkpoint(job_id, "decoding", 5)
        import librosa

        audio: np.ndarray | None = None
        if meeting.get("processing_mode") == "meeting":
            audio, _ = await asyncio.to_thread(
                librosa.load, audio_path, sr=config.audio.sample_rate, mono=True
            )
            if len(audio) == 0:
                raise PermanentJobError("audio contains no samples")
            duration = len(audio) / config.audio.sample_rate
        else:
            duration = float(meeting.get("duration_sec") or 0)
            if duration <= 0:
                duration = float(await asyncio.to_thread(librosa.get_duration, path=audio_path))
            if duration <= 0:
                raise PermanentJobError("audio contains no samples")
        self.meeting_repo.update(
            meeting_id, status="processing", duration_sec=duration, error_message=None
        )

        chunk_plan = (
            await asyncio.to_thread(
                plan_audio_chunks,
                np.asarray(audio, dtype=np.float32),
                config.audio.sample_rate,
                config.audio.upload_chunk_duration,
                config.audio.upload_overlap_duration,
            )
            if audio is not None else plan_time_chunks(
                duration,
                config.audio.upload_chunk_duration,
                config.audio.upload_overlap_duration,
            )
        )
        diarize_first = (
            meeting.get("processing_mode") == "meeting"
            and audio is not None
            and hasattr(engines.asr, "asr_model")
            and not getattr(engines.asr.asr_model, "forced_aligner", None)
        )

        asr_segments: list[dict] = []
        observed_granularities: set[str] = set()
        observed_languages: set[str] = set()
        final_segments: list[dict] = []
        alignment_method = "none"
        diarization_status = "not_requested"
        diarization_error: str | None = None

        if diarize_first:
            self._last_diarization_provider: str | None = None
            self._last_diarization_turns: list[tuple[float, float, str]] = []
            await self._checkpoint(job_id, "identifying-speakers", 25)
            async with self.runtime.inference.offline():
                _, diarization_status, diarization_error = (
                    await await_uninterruptible(
                        asyncio.to_thread(
                            self._offline_diarize, audio_path, [], audio,
                        )
                    )
                )
            self.meeting_repo.update(
                meeting_id,
                diarization_status=diarization_status,
                diarization_error=diarization_error,
            )
            turns = getattr(self, "_last_diarization_turns", None) or []
            if diarization_status == "completed" and turns:
                await self._checkpoint(job_id, "transcribing", 55)
                turn_segments = await self._transcribe_speaker_turns(
                    job_id, engines.asr, audio, turns
                )
                if turn_segments:
                    asr_segments = turn_segments
                    final_segments = turn_segments
                    observed_granularities.add("none")
                    alignment_method = "turn-segmented"
            if not final_segments:
                asr_segments, observed_granularities, observed_languages = (
                    await self._transcribe_chunks(
                        job_id, engines.asr, audio, audio_path, chunk_plan
                    )
                )
                final_segments = asr_segments
                alignment_method = "anonymous" if diarization_status != "completed" else "segment-overlap"
        else:
            asr_segments, observed_granularities, observed_languages = (
                await self._transcribe_chunks(
                    job_id, engines.asr, audio, audio_path, chunk_plan
                )
            )
            final_segments = asr_segments
            if meeting.get("processing_mode") == "meeting":
                if (
                    meeting.get("source") == "upload"
                    and meeting.get("transcript_state") == "draft"
                    and asr_segments
                ):
                    await self._checkpoint(job_id, "publishing-draft", 72)
                    self.meeting_repo.replace_generated_transcript(
                        meeting_id,
                        [
                            {
                                "segment_index": index,
                                "text": str(segment.get("text") or ""),
                                "start_time": float(segment.get("start", 0)),
                                "end_time": float(segment.get("end", 0)),
                                "speaker_label": None,
                                "confidence": segment.get("confidence"),
                                "words": segment.get("words"),
                            }
                            for index, segment in enumerate(asr_segments)
                            if str(segment.get("text") or "").strip()
                        ],
                    )
                self._last_diarization_provider = None
                self._last_diarization_turns = []
                await self._checkpoint(job_id, "identifying-speakers", 75)
                async with self.runtime.inference.offline():
                    final_segments, diarization_status, diarization_error = (
                        await await_uninterruptible(
                            asyncio.to_thread(
                                self._offline_diarize, audio_path, asr_segments, audio,
                            )
                        )
                    )
                self.meeting_repo.update(
                    meeting_id,
                    diarization_status=diarization_status,
                    diarization_error=diarization_error,
                )
                alignment_method = (
                    "word-overlap"
                    if any(segment.get("words") for segment in asr_segments)
                    else "segment-overlap"
                ) if diarization_status == "completed" else "anonymous"
                turns = getattr(self, "_last_diarization_turns", None) or []
                distinct_speakers = {str(t[2]) for t in turns if len(t) >= 3}
                if (
                    diarization_status == "completed"
                    and audio is not None
                    and not any(segment.get("words") for segment in asr_segments)
                    and len(distinct_speakers) >= 2
                    and len(asr_segments) < len(turns)
                ):
                    turn_segments = await self._transcribe_speaker_turns(
                        job_id, engines.asr, audio, turns
                    )
                    if turn_segments:
                        final_segments = turn_segments
                        alignment_method = "turn-segmented"

        await self._checkpoint(job_id, "saving", 92)
        # 全部 chunk 转写后无任何有效文本:音频过短或纯静音。
        # 不应标记 ready,落 failed 让用户知道转写未产出。
        if not final_segments and not asr_segments:
            raise PermanentJobError("音频过短或未识别到有效语音")
        generated_at = datetime.now(timezone.utc).isoformat()
        manifest = {
            "version": 1,
            "strategy": "external-diarization" if alignment_method not in {"none", "anonymous"} else "transcription-only",
            "asr": {
                **_asr_provenance(engines.asr),
                "timestamp_granularity": max(
                    observed_granularities or {"none"},
                    key={"none": 0, "segment": 1, "word": 2}.get,
                ),
                "language": next(iter(observed_languages), None),
                "chunk_duration_sec": config.audio.upload_chunk_duration,
                "chunk_overlap_sec": config.audio.upload_overlap_duration,
                "offline_concurrency": config.audio.asr_offline_concurrency,
            },
            "diarization": {
                "provider": (
                    (getattr(self, "_last_diarization_provider", None) or "pyannote-community-1")
                    if meeting.get("processing_mode") == "meeting"
                    else None
                ),
                "status": diarization_status if meeting.get("processing_mode") == "meeting" else "not_requested",
                "alignment": alignment_method,
            },
            "speaker_identity": _speaker_provenance(engines.speaker) if engines.speaker is not None else None,
            "generated_at": generated_at,
        }
        if (
            meeting.get("processing_mode") == "meeting"
            and diarization_status == "completed"
            and audio is not None
            and self.people_repo is not None
            and engines.speaker is not None
            and hasattr(engines.speaker, "extract_feat")
            and len(final_segments) >= 2
        ):
            async with self.runtime.inference.offline():
                final_segments = await await_uninterruptible(
                    asyncio.to_thread(
                        self._split_mixed_speaker_clusters,
                        audio,
                        final_segments,
                        engines.speaker,
                    )
                )
        replacement = [
            {
                "segment_index": index,
                "text": str(segment.get("text") or ""),
                "start_time": float(segment.get("start", 0)),
                "end_time": float(segment.get("end", 0)),
                "speaker_label": segment.get("speaker"),
                "confidence": segment.get("confidence"),
                "words": segment.get("words"),
            }
            for index, segment in enumerate(final_segments)
            if str(segment.get("text") or "").strip()
        ]
        self.meeting_repo.replace_generated_transcript(
            meeting_id, replacement, processing_manifest=manifest
        )
        if (
            meeting.get("processing_mode") == "meeting"
            and audio is not None
            and self.people_repo is not None
            and engines.speaker is not None
        ):
            try:
                await self._match_known_people(
                    meeting_id, audio, final_segments, engines.speaker
                )
            except Exception:
                logger.warning(
                    "人物声纹建议生成失败；保留已完成的会议文稿",
                    exc_info=True,
                )
        # meeting ready 与 job completed 同事务,避免崩溃窗口 ready+job_running
        # 矛盾态(recover 把 running 回 queued 重跑会把 ready 降级回 processing)。
        # 用 getattr 兼容旧 fake repo(无 mark_completed 时回退多步提交)。
        await self._checkpoint(job_id, "finalizing", 98)
        mark_completed = getattr(self.meeting_repo, "mark_completed", None)
        if mark_completed is not None:
            mark_completed(
                meeting_id,
                job_id,
                datetime.now(timezone.utc).isoformat(),
            )
        else:
            self.meeting_repo.update(meeting_id, status="ready", error_message=None)
            self.job_repo.update(
                job_id,
                status="completed",
                stage="completed",
                progress=100,
                finished_at=datetime.now(timezone.utc).isoformat(),
            )
        if self.event_bus is not None:
            self.event_bus.publish(
                {
                    "type": "job_update",
                    "job_id": job_id,
                    "meeting_id": meeting_id,
                    "status": "completed",
                    "stage": "completed",
                    "progress": 100,
                }
            )
        db = getattr(self.meeting_repo, "db", None)
        if db is not None:
            try:
                from app.repositories.settings import SettingsRepository
                from app.services.webhook import dispatch_webhook_event

                await dispatch_webhook_event(
                    SettingsRepository(db),
                    "meeting.completed",
                    {
                        "meeting_id": meeting_id,
                        "job_id": job_id,
                        "title": meeting.get("title"),
                        "duration_sec": meeting.get("duration_sec"),
                    },
                )
            except Exception:
                logger.debug("[WEBHOOK] meeting.completed 推送失败", exc_info=True)

    async def _transcribe_chunks(
        self,
        job_id: str,
        asr_engine: object,
        audio: np.ndarray | None,
        audio_path: str,
        chunk_plan: list[tuple[float, float]],
    ) -> tuple[list[dict], set[str], set[str]]:
        """Run durable ASR chunks with bounded concurrency and checkpointing."""
        if not hasattr(self.job_repo, "initialize_chunks"):
            return await self._transcribe_chunks_legacy(
                job_id, asr_engine, audio, audio_path, chunk_plan
            )
        self.job_repo.initialize_chunks(job_id, chunk_plan)
        persisted = self.job_repo.list_chunks(job_id)
        total = len(persisted)
        observed_granularities: set[str] = set()
        observed_languages: set[str] = set()
        results: dict[int, dict] = {}
        for item in persisted:
            if item.get("status") == "completed" and item.get("result_json"):
                import json

                results[int(item["chunk_index"])] = json.loads(item["result_json"])

        concurrency = max(1, int(config.audio.asr_offline_concurrency))
        while len(results) < total:
            await self._checkpoint(
                job_id, "transcribing", 10 + round(60 * len(results) / max(1, total))
            )
            claimed = self.job_repo.claim_chunks(job_id, concurrency)
            if not claimed:
                current_chunks = self.job_repo.list_chunks(job_id)
                failed = [
                    item for item in current_chunks
                    if item.get("status") == "failed"
                ]
                if failed:
                    raise PermanentJobError(
                        f"音频分片处理失败: chunk {failed[0]['chunk_index']}"
                    )
                if not any(item.get("status") == "queued" for item in current_chunks):
                    raise RuntimeError(
                        f"任务 {job_id} 无可认领分片且未完成 (completed={len(results)}/{total})"
                    )
                await asyncio.sleep(0.05)
                continue

            async def process(item: dict) -> tuple[int, dict]:
                index = int(item["chunk_index"])
                start = float(item["start_sec"])
                end = float(item["end_sec"])
                if audio is not None:
                    start_sample = max(0, int(start * config.audio.sample_rate))
                    end_sample = min(len(audio), int(end * config.audio.sample_rate))
                    chunk = audio[start_sample:end_sample]
                else:
                    import librosa

                    chunk, _ = await asyncio.to_thread(
                        librosa.load,
                        audio_path,
                        sr=config.audio.sample_rate,
                        mono=True,
                        offset=start,
                        duration=end - start,
                    )
                try:
                    async with self.runtime.inference.offline():
                        raw = await await_uninterruptible(
                            asr_engine.run_asr(chunk, use_preprocessing=True)
                        )
                    result = normalize_offline_asr_result(
                        raw, audio_duration=len(chunk) / config.audio.sample_rate
                    )
                    if not self.job_repo.complete_chunk(job_id, index, result):
                        raise PermanentJobError(f"无法保存音频分片 {index} 的结果")
                    return index, result
                except JobCancelled:
                    raise
                except Exception as exc:
                    attempt = int(item.get("attempt_count") or 0)
                    retryable = attempt < 3 and not isinstance(exc, PermanentJobError)
                    self.job_repo.fail_chunk(job_id, index, str(exc), retryable=retryable)
                    if not retryable:
                        raise
                    raise RuntimeError(f"chunk {index} transient failure: {exc}") from exc

            batch = await asyncio.gather(
                *(asyncio.create_task(process(item)) for item in claimed),
                return_exceptions=True,
            )
            for result in batch:
                if isinstance(result, JobCancelled):
                    raise result
                if isinstance(result, Exception):
                    # Retryable failures are returned to the queue. Continue the
                    # job so other chunks can make progress before the retry.
                    continue
                index, normalized = result
                results[index] = normalized

        ordered_segments: list[dict] = []
        previous_end = 0.0
        for item in persisted:
            index = int(item["chunk_index"])
            result = results[index]
            start = float(item["start_sec"])
            end = float(item["end_sec"])
            observed_granularities.add(str(result.get("timestamp_granularity", "none")))
            if result.get("language"):
                observed_languages.add(str(result["language"]))
            current = segments_from_asr_result(result, start, end)
            if ordered_segments and current:
                boundary = (previous_end + start) / 2.0
                ordered_segments, current = reconcile_chunk_boundary(
                    ordered_segments, current, boundary
                )
            ordered_segments.extend(
                segment for segment in current if segment["text"].strip()
            )
            previous_end = end
        return ordered_segments, observed_granularities, observed_languages

    async def _transcribe_chunks_legacy(
        self,
        job_id: str,
        asr_engine: object,
        audio: np.ndarray | None,
        audio_path: str,
        chunk_plan: list[tuple[float, float]],
    ) -> tuple[list[dict], set[str], set[str]]:
        """Compatibility path for small fake repositories used by integrations/tests."""
        segments: list[dict] = []
        granularities: set[str] = set()
        languages: set[str] = set()
        previous_end = 0.0
        for index, (start, end) in enumerate(chunk_plan):
            await self._checkpoint(
                job_id, "transcribing", 10 + round(60 * index / max(1, len(chunk_plan)))
            )
            if audio is not None:
                chunk = audio[
                    int(start * config.audio.sample_rate):
                    int(end * config.audio.sample_rate)
                ]
            else:
                import librosa

                chunk, _ = await asyncio.to_thread(
                    librosa.load,
                    audio_path,
                    sr=config.audio.sample_rate,
                    mono=True,
                    offset=start,
                    duration=end - start,
                )
            async with self.runtime.inference.offline():
                raw = await await_uninterruptible(
                    asr_engine.run_asr(chunk, use_preprocessing=True)
                )
            result = normalize_offline_asr_result(
                raw, audio_duration=len(chunk) / config.audio.sample_rate
            )
            granularities.add(str(result.get("timestamp_granularity", "none")))
            if result.get("language"):
                languages.add(str(result["language"]))
            current = segments_from_asr_result(result, start, end)
            if segments and current:
                segments, current = reconcile_chunk_boundary(
                    segments, current, (previous_end + start) / 2.0
                )
            segments.extend(segment for segment in current if segment["text"].strip())
            previous_end = end
        return segments, granularities, languages

    def _offline_diarize(
        self,
        audio_path: str,
        segments: list[dict],
        audio: np.ndarray | None = None,
    ) -> tuple[list[dict], str, str | None]:
        """离线说话人分离（pyannote 优先，无 token 时自动回退本地聚类分离）。"""
        engine_pref = os.environ.get("DIARIZATION_ENGINE", "auto").lower().strip()
        if engine_pref == "off":
            return segments, "unavailable", "DIARIZATION_ENGINE=off"

        pyannote_err: str | None = None
        if engine_pref in {"auto", "pyannote"}:
            try:
                from app.services.pyannote_diarization import get_pyannote_diarizer

                diarizer = get_pyannote_diarizer()
                if diarizer.enabled:
                    if audio is not None:
                        turns = diarizer.diarize(
                            audio_path,
                            waveform=audio,
                            sample_rate=config.audio.sample_rate,
                        )
                    else:
                        turns = diarizer.diarize(audio_path)
                    if turns:
                        from app.services.local_diarization import absorb_micro_turns

                        smoothed_turns = self._merge_diarization_turns(
                            turns, max_gap_sec=0.6
                        )
                        smoothed_turns = absorb_micro_turns(
                            smoothed_turns, min_turn_sec=1.0, max_gap_sec=0.6
                        )
                        if audio is not None:
                            snapshot = (
                                self.runtime.snapshot()
                                if self.runtime is not None and hasattr(self.runtime, "snapshot")
                                else None
                            )
                            speaker_engine = snapshot.speaker if snapshot is not None else None
                            if speaker_engine is not None and hasattr(speaker_engine, "extract_feat"):
                                smoothed_turns = self._recluster_diarization_turns(
                                    audio, smoothed_turns, speaker_engine
                                )
                        self._last_diarization_provider = "pyannote-community-1"
                        self._last_diarization_turns = list(smoothed_turns)
                        return align_speakers_to_segments(smoothed_turns, segments), "completed", None
                    pyannote_err = diarizer.last_error or "未检测到可用的说话人片段"
                else:
                    pyannote_err = getattr(diarizer, "last_error", None) or "说话人分离模型未配置"
            except Exception as exc:
                logger.warning("pyannote 说话人分离不可用: %s", exc)
                pyannote_err = str(exc)[:500]

        if engine_pref in {"auto", "diarizen"}:
            try:
                from app.services.diarizen_diarization import get_diarizen_diarizer

                dz = get_diarizen_diarizer()
                if dz.enabled:
                    dz_turns = dz.diarize(
                        audio_path,
                        waveform=audio,
                        sample_rate=config.audio.sample_rate,
                    )
                    if dz_turns:
                        from app.services.local_diarization import absorb_micro_turns

                        smoothed = absorb_micro_turns(
                            self._merge_diarization_turns(dz_turns, max_gap_sec=0.6),
                            min_turn_sec=1.0,
                            max_gap_sec=0.6,
                        )
                        self._last_diarization_provider = "diarizen"
                        self._last_diarization_turns = list(smoothed)
                        return align_speakers_to_segments(smoothed, segments), "completed", None
            except Exception as exc:
                logger.warning("DiariZen 说话人分离不可用: %s", exc)

        if engine_pref in {"auto", "local", "local_clustering", "ahc"} and audio is not None:
            snapshot = (
                self.runtime.snapshot()
                if self.runtime is not None and hasattr(self.runtime, "snapshot")
                else None
            )
            speaker_engine = snapshot.speaker if snapshot is not None else None
            asr_engine = snapshot.asr if snapshot is not None else None
            if speaker_engine is not None and hasattr(speaker_engine, "extract_feat"):
                try:
                    from app.services.local_diarization import LocalClusteringDiarizer

                    local_diarizer = LocalClusteringDiarizer(
                        extract_fn=speaker_engine.extract_feat,
                        extract_batch_fn=getattr(speaker_engine, "extract_feat_batch", None),
                        vad_model=getattr(asr_engine, "vad_model", None),
                    )
                    turns = local_diarizer.diarize_waveform(
                        audio, sample_rate=config.audio.sample_rate
                    )
                    if turns:
                        self._last_diarization_provider = "local-clustering"
                        self._last_diarization_turns = list(turns)
                        return align_speakers_to_segments(turns, segments), "completed", None
                except Exception as exc:
                    logger.warning("本地聚类说话人分离失败: %s", exc)

        return segments, "unavailable", pyannote_err or "说话人分离模型未配置"

    @staticmethod
    def _split_long_turns_by_change_points(
        audio: np.ndarray,
        turns: list[tuple[float, float, str]],
        speaker_engine: object,
        *,
        min_split_turn_sec: float = 12.0,
        window_sec: float = 2.5,
        hop_sec: float = 2.5,
        change_sim_threshold: float = 0.35,
    ) -> list[tuple[float, float, str]]:
        """Detect missed speaker switches inside long diarization turns."""
        sample_rate = config.audio.sample_rate
        win_samples = int(window_sec * sample_rate)
        hop_samples = int(hop_sec * sample_rate)
        out: list[tuple[float, float, str]] = []

        for st, et, lbl in turns:
            if (et - st) < min_split_turn_sec:
                out.append((st, et, lbl))
                continue
            s_idx = max(0, int(st * sample_rate))
            e_idx = min(len(audio), int(et * sample_rate))
            if (e_idx - s_idx) < win_samples + hop_samples:
                out.append((st, et, lbl))
                continue

            sub_vecs: list[tuple[float, np.ndarray]] = []
            pos = s_idx
            while pos + win_samples <= e_idx:
                piece = np.asarray(audio[pos : pos + win_samples], dtype=np.float32)
                res = speaker_engine.extract_feat(piece)
                emb = res[0] if isinstance(res, tuple) else res
                if emb is not None:
                    vec = np.asarray(emb, dtype=np.float32).reshape(-1)
                    norm = float(np.linalg.norm(vec))
                    if np.isfinite(vec).all() and norm > 1e-6:
                        sub_vecs.append((pos / float(sample_rate), vec / norm))
                pos += hop_samples

            if len(sub_vecs) < 3:
                out.append((st, et, lbl))
                continue

            split_points: list[float] = [st]
            for i in range(1, len(sub_vecs)):
                sim = float(np.dot(sub_vecs[i - 1][1], sub_vecs[i][1]))
                if sim < change_sim_threshold:
                    mid = round((sub_vecs[i - 1][0] + sub_vecs[i][0] + window_sec) / 2.0, 3)
                    if mid - split_points[-1] >= 2.0 and (et - mid) >= 2.0:
                        split_points.append(mid)
            split_points.append(et)

            for idx_p in range(len(split_points) - 1):
                out.append((split_points[idx_p], split_points[idx_p + 1], lbl))
        return out

    @staticmethod
    def _recluster_diarization_turns(
        audio: np.ndarray,
        turns: list[tuple[float, float, str]],
        speaker_engine: object,
        *,
        distance_threshold: float = 0.45,
        core_min_sec: float = 1.8,
    ) -> list[tuple[float, float, str]]:
        """Two-stage VBx-inspired re-clustering using Mandarin speaker embeddings.

        Stage 1: Cluster reliable core turns (>= core_min_sec) so short noisy turns
                 cannot corrupt speaker centroids.
        Stage 2: Assign shorter turns to the nearest core speaker centroid by cosine
                 similarity (or nearest temporal neighbor when embedding is unavailable).
        Stage 3: Apply HMM-style single-turn flicker smoothing and merge adjacent turns.
        """
        if not turns:
            return turns
        turns = MeetingProcessor._split_long_turns_by_change_points(
            audio, turns, speaker_engine
        )
        if len(turns) < 2:
            return turns
        from app.services.audio_preprocess import normalize_for_speaker_embedding
        from app.services.local_diarization import (
            absorb_micro_turns,
            cluster_embeddings,
            smooth_speaker_labels,
        )

        sample_rate = config.audio.sample_rate
        turn_vecs: dict[int, tuple[np.ndarray, float]] = {}
        for idx, (st, et, _) in enumerate(turns):
            dur = et - st
            if dur < 0.6:
                continue
            s_idx = max(0, int(st * sample_rate))
            e_idx = min(len(audio), int(et * sample_rate))
            if e_idx <= s_idx:
                continue
            piece = np.asarray(audio[s_idx:e_idx], dtype=np.float32)
            trimmed = MeetingProcessor._trim_piece_silence(piece, sample_rate)
            if len(trimmed) < int(0.5 * sample_rate):
                trimmed = piece
            cleaned = normalize_for_speaker_embedding(trimmed, sample_rate)
            res = speaker_engine.extract_feat(cleaned)
            emb = res[0] if isinstance(res, tuple) else res
            if emb is None:
                continue
            vec = np.asarray(emb, dtype=np.float32).reshape(-1)
            norm = float(np.linalg.norm(vec))
            if not np.isfinite(vec).all() or norm <= 1e-6:
                continue
            turn_vecs[idx] = (vec / norm, dur)

        core_indices = [i for i, (_, d) in turn_vecs.items() if d >= core_min_sec]
        if len(core_indices) < 2:
            core_indices = [i for i, (_, d) in turn_vecs.items() if d >= 1.0]
        if len(core_indices) < 2:
            return turns

        core_vecs = np.stack([turn_vecs[i][0] for i in core_indices])
        core_cluster_ids = cluster_embeddings(
            core_vecs, distance_threshold=distance_threshold, method="ahc"
        )
        idx_to_cluster: dict[int, int] = dict(zip(core_indices, core_cluster_ids))

        # Build duration-weighted centroids for each core cluster.
        centroids: dict[int, np.ndarray] = {}
        for cid in set(core_cluster_ids):
            members = [i for i in core_indices if idx_to_cluster[i] == cid]
            ws = np.array([min(turn_vecs[i][1], 10.0) for i in members], dtype=np.float32)
            mean = np.average(np.stack([turn_vecs[i][0] for i in members]), axis=0, weights=ws)
            m_norm = float(np.linalg.norm(mean))
            if m_norm > 1e-6:
                centroids[cid] = mean / m_norm

        # Stage 2: Assign non-core turns to nearest centroid (or nearest neighbor).
        for idx, (st, et, _) in enumerate(turns):
            if idx in idx_to_cluster:
                continue
            if idx in turn_vecs and centroids:
                vec = turn_vecs[idx][0]
                best_cid, best_sim = max(
                    ((cid, float(np.dot(vec, c))) for cid, c in centroids.items()),
                    key=lambda pair: pair[1],
                )
                if best_sim >= 0.25:
                    idx_to_cluster[idx] = best_cid
                    continue
            nearest_idx = min(
                core_indices,
                key=lambda vi: min(abs(turns[vi][0] - et), abs(st - turns[vi][1])),
            )
            idx_to_cluster[idx] = idx_to_cluster[nearest_idx]

        # Stage 3: HMM-style flicker smoothing over turns that have embeddings.
        emb_ordered_indices = [i for i in range(len(turns)) if i in turn_vecs]
        if len(emb_ordered_indices) >= 3:
            seq_labels = [idx_to_cluster[i] for i in emb_ordered_indices]
            seq_embs = np.stack([turn_vecs[i][0] for i in emb_ordered_indices])
            smoothed_seq = smooth_speaker_labels(seq_labels, seq_embs, min_neighbor_sim=0.38)
            for i, new_cid in zip(emb_ordered_indices, smoothed_seq):
                idx_to_cluster[i] = new_cid

        reassigned: list[tuple[float, float, str]] = []
        for idx, (st, et, orig_lbl) in enumerate(turns):
            cid = idx_to_cluster.get(idx)
            lbl = f"SPEAKER_{cid:02d}" if cid is not None else orig_lbl
            reassigned.append((st, et, lbl))

        merged = MeetingProcessor._merge_diarization_turns(reassigned, max_gap_sec=0.6)
        return absorb_micro_turns(merged, min_turn_sec=1.0, max_gap_sec=0.6)

    @staticmethod
    def _merge_diarization_turns(
        turns: list[tuple[float, float, str]],
        *,
        max_gap_sec: float = 1.0,
        max_chunk_sec: float = 30.0,
    ) -> list[tuple[float, float, str]]:
        ordered = sorted(
            ((float(s), float(e), str(lbl)) for s, e, lbl in turns if float(e) > float(s)),
            key=lambda item: (item[0], item[1]),
        )
        merged: list[tuple[float, float, str]] = []
        for start, end, label in ordered:
            if (
                merged
                and merged[-1][2] == label
                and (start - merged[-1][1]) <= max_gap_sec
                and (end - merged[-1][0]) <= max_chunk_sec
            ):
                p_start, p_end, _ = merged[-1]
                merged[-1] = (p_start, max(p_end, end), label)
            else:
                merged.append((start, end, label))
        return merged

    async def _transcribe_speaker_turns(
        self,
        job_id: str,
        asr_engine: object,
        audio: np.ndarray,
        turns: list[tuple[float, float, str]],
    ) -> list[dict]:
        """Re-transcribe per diarization turn when ASR lacks word timestamps."""
        merged = self._merge_diarization_turns(turns)
        if not merged:
            return []
        sample_rate = config.audio.sample_rate
        total_sec = len(audio) / float(sample_rate)
        segments: list[dict] = []
        for idx, (t_start, t_end, spk) in enumerate(merged):
            if self.job_repo is not None:
                job_row = self.job_repo.get(job_id)
                if job_row is not None and job_row.get("status") == "cancelled":
                    raise JobCancelled()
            prev_end = merged[idx - 1][1] if idx > 0 else 0.0
            next_start = merged[idx + 1][0] if idx + 1 < len(merged) else total_sec
            pad_left = max(0.0, min(t_start - 0.10, (prev_end + t_start) / 2.0))
            pad_right = min(total_sec, max(t_end + 0.10, t_end))
            if idx + 1 < len(merged):
                pad_right = min(pad_right, (t_end + next_start) / 2.0)
            s_idx = max(0, int(pad_left * sample_rate))
            e_idx = min(len(audio), int(pad_right * sample_rate))
            if e_idx - s_idx < int(0.25 * sample_rate):
                continue
            chunk = audio[s_idx:e_idx]
            async with self.runtime.inference.offline():
                raw = await await_uninterruptible(
                    asr_engine.run_asr(chunk, use_preprocessing=True)
                )
            result = normalize_offline_asr_result(
                raw, audio_duration=len(chunk) / float(sample_rate)
            )
            text = str(result.get("text") or "").strip()
            if not text:
                continue
            segments.append(
                {
                    "start": round(t_start, 3),
                    "end": round(t_end, 3),
                    "text": text,
                    "speaker": spk,
                    "confidence": result.get("confidence"),
                }
            )
        return segments

    async def _checkpoint(self, job_id: str, stage: str, progress: int) -> None:
        job = self.job_repo.get(job_id)
        if job is None or job.get("cancel_requested"):
            raise JobCancelled()
        self.job_repo.update(job_id, stage=stage, progress=progress)
        if self.event_bus is not None:
            self.event_bus.publish(
                {
                    "type": "job_update",
                    "job_id": job_id,
                    "meeting_id": job.get("meeting_id"),
                    "status": "running",
                    "stage": stage,
                    "progress": progress,
                }
            )

    @staticmethod
    def _trim_piece_silence(piece: np.ndarray, sample_rate: int) -> np.ndarray:
        """Trim leading/trailing low-energy silence before embedding extraction."""
        if piece.size == 0 or sample_rate <= 0:
            return piece
        frame_len = max(1, int(sample_rate * 0.02))
        n_frames = piece.size // frame_len
        if n_frames <= 2:
            return piece
        frames = piece[: n_frames * frame_len].reshape(n_frames, frame_len)
        frame_rms = np.sqrt(np.mean(np.square(frames, dtype=np.float64), axis=1))
        active = np.flatnonzero(frame_rms >= 0.006)
        if active.size == 0:
            return piece
        pad_frames = 5  # 100ms context on each side
        lo = max(0, int(active[0]) - pad_frames) * frame_len
        hi = min(piece.size, (int(active[-1]) + 1 + pad_frames) * frame_len)
        return piece[lo:hi] if hi > lo else piece

    def _split_mixed_speaker_clusters(
        self,
        audio: np.ndarray,
        segments: list[dict],
        speaker_engine: object,
    ) -> list[dict]:
        """Split diarization clusters that accidentally merged an enrolled person with others."""
        from app.services.voice_matcher import classify_person_match, match_person
        from engine.speaker.speaker_factory import embedding_model_id

        sample_rate = config.audio.sample_rate
        model_id = embedding_model_id(speaker_engine)
        dim = int(getattr(speaker_engine, "embedding_dim", 0) or 0)
        if not model_id or dim <= 0:
            return segments
        samples = self.people_repo.matching_samples(model_id, dim)
        if not samples:
            return segments

        threshold, margin = config.speaker.person_match_policy(model_id)
        auto_threshold, auto_margin = config.speaker.person_auto_match_policy(model_id)

        grouped: dict[str, list[int]] = {}
        used_labels: set[str] = set()
        for idx, seg in enumerate(segments):
            lbl = seg.get("speaker")
            if lbl:
                s_lbl = str(lbl)
                used_labels.add(s_lbl)
                grouped.setdefault(s_lbl, []).append(idx)

        next_spk_num = 0
        while f"SPEAKER_{next_spk_num:02d}" in used_labels:
            next_spk_num += 1

        out = [dict(s) for s in segments]
        for label, idxs in grouped.items():
            if len(idxs) < 2:
                continue
            seg_vecs: list[tuple[int, np.ndarray, float]] = []
            for idx in idxs:
                st = max(0, int(float(out[idx].get("start", 0)) * sample_rate))
                en = min(len(audio), int(float(out[idx].get("end", 0)) * sample_rate))
                dur = (en - st) / float(sample_rate)
                if dur < 1.2:
                    continue
                trimmed = self._trim_piece_silence(
                    np.asarray(audio[st:en], dtype=np.float32), sample_rate
                )
                if len(trimmed) < int(0.8 * sample_rate):
                    continue
                res = speaker_engine.extract_feat(trimmed)
                emb = res[0] if isinstance(res, tuple) else res
                if emb is None:
                    continue
                vec = np.asarray(emb, dtype=np.float32).reshape(-1)
                norm = float(np.linalg.norm(vec))
                if not np.isfinite(vec).all() or norm <= 1e-6 or vec.size != dim:
                    continue
                seg_vecs.append((idx, vec / norm, dur))
            if len(seg_vecs) < 2:
                continue

            weights = [min(d, 10.0) for _, _, d in seg_vecs]
            centroid = np.average(np.stack([v for _, v, _ in seg_vecs]), axis=0, weights=weights)
            c_norm = float(np.linalg.norm(centroid))
            if c_norm <= 1e-6:
                continue
            centroid /= c_norm
            whole = classify_person_match(
                centroid,
                samples,
                model_id=model_id,
                speech_duration=sum(d for _, _, d in seg_vecs),
                suggestion_threshold=threshold,
                suggestion_margin=margin,
                auto_threshold=auto_threshold,
                auto_margin=auto_margin,
            )
            if whole.person_id is not None:
                continue

            per_person_hits: dict[str, list[tuple[int, float, float]]] = {}
            for idx, v, dur in seg_vecs:
                pid, sc = match_person(
                    v, samples, threshold=threshold, margin=margin, model_id=model_id
                )
                if pid:
                    per_person_hits.setdefault(pid, []).append((idx, sc, dur))
            if not per_person_hits:
                continue

            best_pid, hits = max(
                per_person_hits.items(),
                key=lambda kv: sum(d for _, _, d in kv[1]),
            )
            if sum(d for _, _, d in hits) < 1.5 or len(hits) >= len(seg_vecs):
                continue
            hit_idxs = {idx for idx, _, _ in hits}
            # 确认同簇中存在明显不属于该人物的片段，才拆分出独立说话人
            non_matching = [
                idx for idx, v, _ in seg_vecs
                if idx not in hit_idxs
                and match_person(v, [s for s in samples if s["person_id"] == best_pid], threshold=threshold - 0.12, margin=0.0, model_id=model_id)[0] is None
            ]
            if not non_matching:
                continue

            new_label = f"SPEAKER_{next_spk_num:02d}"
            used_labels.add(new_label)
            while f"SPEAKER_{next_spk_num:02d}" in used_labels:
                next_spk_num += 1
            for idx in hit_idxs:
                out[idx]["speaker"] = new_label
        return out

    async def _match_known_people(
        self,
        meeting_id: str,
        audio: np.ndarray,
        segments: list[dict],
        speaker_engine: object,
    ) -> None:
        from app.services.voice_matcher import classify_person_match
        from engine.speaker.speaker_factory import embedding_model_id

        sample_rate = config.audio.sample_rate
        grouped: dict[str, list[tuple[np.ndarray, float]]] = {}
        for segment in segments:
            label = segment.get("speaker")
            if not label:
                continue
            start = max(0, int(float(segment.get("start", 0)) * sample_rate))
            end = min(len(audio), int(float(segment.get("end", 0)) * sample_rate))
            duration = (end - start) / sample_rate
            if duration >= 1.0:
                grouped.setdefault(str(label), []).append((audio[start:end], duration))
        prepared: list[tuple[str, np.ndarray, float]] = []
        for label, pieces in grouped.items():
            # Discontinuous turns must not be concatenated into an artificial
            # waveform. Use a bounded, duration-weighted prototype instead.
            pieces = sorted(pieces, key=lambda item: item[1], reverse=True)[:8]
            if sum(duration for _, duration in pieces) < 2.0:
                continue
            def _extract_speaker_pieces() -> tuple[list[np.ndarray], list[float], list[float]]:
                trimmed_list: list[np.ndarray] = []
                trimmed_durs: list[float] = []
                raw_durs: list[float] = []
                for speaker_audio, duration in pieces:
                    trimmed = self._trim_piece_silence(
                        np.asarray(speaker_audio, dtype=np.float32), sample_rate
                    )
                    if len(trimmed) < int(0.8 * sample_rate):
                        continue
                    trimmed_list.append(trimmed)
                    trimmed_durs.append(min(len(trimmed) / float(sample_rate), 10.0))
                    raw_durs.append(duration)
                if not trimmed_list:
                    return [], [], []
                batch_fn = getattr(speaker_engine, "extract_feat_batch", None)
                raw_results = (
                    batch_fn(trimmed_list)
                    if callable(batch_fn)
                    else [speaker_engine.extract_feat(t) for t in trimmed_list]
                )
                vecs: list[np.ndarray] = []
                wts: list[float] = []
                durs: list[float] = []
                for result, weight, dur in zip(raw_results, trimmed_durs, raw_durs):
                    embedding = result[0] if isinstance(result, tuple) else result
                    if embedding is None:
                        continue
                    vec = np.asarray(embedding, dtype=np.float32).reshape(-1)
                    norm = float(np.linalg.norm(vec))
                    if not np.isfinite(vec).all() or norm <= 1e-6:
                        continue
                    vecs.append(vec / norm)
                    wts.append(weight)
                    durs.append(dur)
                return vecs, wts, durs

            async with self.runtime.inference.offline():
                vectors, weights, successful_durations = await await_uninterruptible(
                    asyncio.to_thread(_extract_speaker_pieces)
                )
            if not vectors:
                continue
            if len(vectors) >= 3:
                stacked = np.stack(vectors)
                w_arr = np.array(weights, dtype=np.float32)
                rough = np.average(stacked, axis=0, weights=w_arr)
                r_norm = float(np.linalg.norm(rough))
                if r_norm > 1e-6:
                    rough_unit = rough / r_norm
                    inliers = [
                        i for i, v in enumerate(vectors)
                        if float(np.dot(v, rough_unit)) >= 0.45
                    ]
                    if len(inliers) >= 2:
                        vectors = [vectors[i] for i in inliers]
                        weights = [weights[i] for i in inliers]
            vector = np.average(np.stack(vectors), axis=0, weights=weights)
            vector = vector / (np.linalg.norm(vector) + 1e-6)
            prepared.append((label, vector, sum(successful_durations)))

        for label, vector, total_dur in prepared:
            model_id = embedding_model_id(speaker_engine, int(vector.size))
            samples = self.people_repo.matching_samples(model_id, int(vector.size))
            threshold, margin = config.speaker.person_match_policy(model_id)
            auto_threshold, auto_margin = config.speaker.person_auto_match_policy(
                model_id
            )
            other_vectors = [v for other_lbl, v, _ in prepared if other_lbl != label]
            decision = classify_person_match(
                vector,
                samples,
                model_id=model_id,
                speech_duration=total_dur,
                suggestion_threshold=threshold,
                suggestion_margin=margin,
                auto_threshold=auto_threshold,
                auto_margin=auto_margin,
                meeting_cohort_vectors=other_vectors,
            )
            if decision.person_id:
                self.meeting_repo.suggest_speaker(
                    meeting_id,
                    label,
                    decision.person_id,
                    decision.score,
                    identity_status=decision.status,
                )
