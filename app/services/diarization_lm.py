"""DiarizationLM-inspired semantic speaker attribution post-processing."""

from __future__ import annotations

import json
import re
from typing import Any

_TERMINAL_PUNCT = set("。！？.!?…")
_CONTINUATION_PREFIX = ("的", "了", "吗", "吧", "呢", "啊", "着", "，", "。", "、", ",")


def _heuristic_reassignments(segments: list[dict[str, Any]]) -> list[tuple[int, str]]:
    """Conservative local fallback fixing obvious mid-sentence speaker flickers."""
    changes: list[tuple[int, str]] = []
    n = len(segments)
    if n < 2:
        return changes

    for i in range(1, n):
        prev_s = segments[i - 1]
        cur_s = segments[i]
        prev_spk = prev_s.get("meeting_speaker_id")
        cur_spk = cur_s.get("meeting_speaker_id")
        if not prev_spk or not cur_spk or prev_spk == cur_spk:
            continue

        prev_text = str(prev_s.get("text") or "").strip()
        cur_text = str(cur_s.get("text") or "").strip()
        cur_dur = max(0.0, float(cur_s.get("end_time") or 0.0) - float(cur_s.get("start_time") or 0.0))
        gap = float(cur_s.get("start_time") or 0.0) - float(prev_s.get("end_time") or 0.0)
        if gap > 0.8 or not prev_text or not cur_text:
            continue

        next_same = (
            i + 1 < n and segments[i + 1].get("meeting_speaker_id") == prev_spk
        )
        broken_prev = prev_text[-1] not in _TERMINAL_PUNCT
        short_cont = (len(cur_text) <= 8 or cur_dur < 1.2) and (
            next_same or cur_text.startswith(_CONTINUATION_PREFIX)
        )
        if broken_prev and short_cont:
            changes.append((int(cur_s["id"]), str(prev_spk)))
    return changes


def _parse_llm_reassignments(
    raw: str,
    valid_seg_ids: set[int],
    label_to_spk_id: dict[str, str],
    current_spk_by_seg: dict[int, str | None],
) -> list[tuple[int, str]]:
    """Strictly parse JSON array of {segment_id, speaker_label} from LLM output."""
    match = re.search(r"\[[\s\S]*\]", raw or "")
    if not match:
        return []
    try:
        items = json.loads(match.group(0))
    except Exception:
        return []
    if not isinstance(items, list):
        return []

    changes: list[tuple[int, str]] = []
    seen: set[int] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            sid = int(item.get("segment_id"))
        except Exception:
            continue
        lbl = str(item.get("speaker_label") or "").strip()
        target_spk = label_to_spk_id.get(lbl)
        if sid not in valid_seg_ids or not target_spk or sid in seen:
            continue
        if current_spk_by_seg.get(sid) == target_spk:
            continue
        seen.add(sid)
        changes.append((sid, target_spk))
    return changes


async def refine_speakers_semantically(
    meeting_repo: Any,
    gateway: Any,
    meeting_id: str,
) -> dict[str, Any]:
    """Refine speaker labels using DiarizationLM prompt or local heuristic fallback."""
    detail = meeting_repo.detail(meeting_id)
    if detail is None:
        raise ValueError("会议不存在")
    segments = detail.get("segments") or []
    speakers = detail.get("speakers") or []
    if len(segments) < 2 or len(speakers) < 2:
        return {"updated": 0, "source": "heuristic", "changes": []}

    label_to_spk_id: dict[str, str] = {}
    spk_id_to_label: dict[str, str] = {}
    for sp in speakers:
        sid = str(sp["id"])
        lbl = str(sp.get("label") or "")
        if lbl:
            label_to_spk_id[lbl] = sid
            spk_id_to_label[sid] = lbl
        if sp.get("person_name"):
            label_to_spk_id[str(sp["person_name"])] = sid

    valid_seg_ids = {int(s["id"]) for s in segments}
    current_spk_by_seg = {int(s["id"]): s.get("meeting_speaker_id") for s in segments}

    changes: list[tuple[int, str]] = []
    source = "heuristic"

    if gateway is not None and getattr(gateway.config, "enabled", False):
        lines = []
        for s in segments[:120]:
            lbl = s.get("speaker_label") or spk_id_to_label.get(str(s.get("meeting_speaker_id") or ""), "UNKNOWN")
            lines.append(f"[id={s['id']}] [{lbl}] {s['text']}")
        prompt = (
            "你是一个专业的会议说话人归属校准助手（DiarizationLM）。\n"
            "下面是一段按时间顺序排列的会议转写，可能存在少数因声学切分抖动导致的“半句话被误分给另一个说话人”的问题。\n"
            "请仅找出明显属于误分的片段，返回一个 JSON 数组，每项格式为 "
            '{"segment_id": 片段ID, "speaker_label": "目标说话人标签"}。'
            "规则：\n"
            "1. 只能使用现有说话人标签，不要编造新标签；\n"
            "2. 宁缺毋滥，只修正语义上明显连贯却被拆给不同人的片段；\n"
            "3. 如果没有需要修正的片段，返回 []。\n\n"
            + "\n".join(lines)
        )
        try:
            if getattr(gateway.config, "mock", False):
                changes = _heuristic_reassignments(segments)
                source = "llm"
            elif await gateway.is_available():
                raw = await gateway._call_llm(prompt)
                changes = _parse_llm_reassignments(
                    raw, valid_seg_ids, label_to_spk_id, current_spk_by_seg
                )
                source = "llm"
            else:
                changes = _heuristic_reassignments(segments)
        except Exception:
            changes = _heuristic_reassignments(segments)
    else:
        changes = _heuristic_reassignments(segments)

    if not changes:
        return {"updated": 0, "source": source, "changes": []}

    # Group segment_ids by target speaker_id for clean batch assignment.
    by_target: dict[str, list[int]] = {}
    for seg_id, target_spk in changes:
        by_target.setdefault(target_spk, []).append(seg_id)

    total_updated = 0
    for target_spk, seg_ids in by_target.items():
        total_updated += int(meeting_repo.assign_segments(meeting_id, seg_ids, target_spk))

    return {
        "updated": total_updated,
        "source": source,
        "changes": [
            {
                "segment_id": seg_id,
                "target_speaker_id": target_spk,
                "target_speaker_label": spk_id_to_label.get(target_spk, target_spk),
            }
            for seg_id, target_spk in changes
        ],
    }
