"""Cross-meeting retrieval and grounded Q&A service."""

from __future__ import annotations

from collections import Counter
import math
import re
from typing import Any


def _extract_query_terms(question: str) -> list[str]:
    """Extract search terms (alphanumeric words and CJK chunks) from a question."""
    cleaned = (question or "").strip()
    if not cleaned:
        return []
    terms: list[str] = []
    seen: set[str] = set()
    for token in re.findall(r"[A-Za-z0-9_.-]{2,}|[\u4e00-\u9fff]{2,}", cleaned):
        lowered = token.lower()
        if lowered not in seen:
            seen.add(lowered)
            terms.append(token)
        # For longer CJK phrases, also include 2-char overlapping bigrams for recall.
        if re.fullmatch(r"[\u4e00-\u9fff]{4,}", token):
            for idx in range(len(token) - 1):
                bg = token[idx : idx + 2]
                if bg not in seen:
                    seen.add(bg)
                    terms.append(bg)
    if not terms:
        terms.append(cleaned)
    return terms[:12]


def _fmt_timestamp(seconds: float) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _char_ngrams(text: str) -> Counter[str]:
    cleaned = re.sub(r"\s+", "", (text or "").lower())
    if not cleaned:
        return Counter()
    grams: list[str] = list(cleaned)
    for idx in range(len(cleaned) - 1):
        grams.append(cleaned[idx : idx + 2])
    return Counter(grams)


def _cosine_counter(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    common = set(a) & set(b)
    if not common:
        return 0.0
    dot = sum(a[k] * b[k] for k in common)
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    return dot / max(na * nb, 1e-8)


def _score_hit(text: str, title: str, terms: list[str], q_vec: Counter[str]) -> float:
    hay = f"{title} {text}".lower()
    kw_score = 0.0
    for term in terms:
        if term.lower() in hay:
            kw_score += max(1, len(term))
    sem_score = _cosine_counter(q_vec, _char_ngrams(f"{title} {text}"))
    return kw_score + sem_score * 10.0


def retrieve_relevant_citations(
    meeting_repo: Any,
    *,
    question: str,
    meeting_ids: list[str] | None = None,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Retrieve top matching transcript segments using keyword + char-ngram hybrid scoring."""
    terms = _extract_query_terms(question)
    if not terms:
        return []

    allowed_ids = set(meeting_ids) if meeting_ids else None
    candidates: dict[tuple[str, int], dict[str, Any]] = {}

    # 1. Fast FTS5 / LIKE recall pass.
    queries = [question.strip(), *terms]
    seen_q: set[str] = set()
    for q in queries:
        if not q or q in seen_q:
            continue
        seen_q.add(q)
        try:
            hits = meeting_repo.search(q, limit=30)
        except Exception:
            hits = []
        for hit in hits:
            mid = str(hit.get("meeting_id") or "")
            sid = int(hit.get("segment_id") or 0)
            if not mid or (allowed_ids is not None and mid not in allowed_ids):
                continue
            key = (mid, sid)
            if key not in candidates:
                candidates[key] = dict(hit)

    # 2. Semantic fallback/augmentation over recent ready meetings when recall is sparse.
    if len(candidates) < limit and hasattr(meeting_repo, "list") and hasattr(meeting_repo, "detail"):
        try:
            listed = meeting_repo.list(limit=25)
            rows = listed.get("items", []) if isinstance(listed, dict) else list(listed)
            for row in rows:
                mid = str(row.get("id") or "")
                if not mid or (allowed_ids is not None and mid not in allowed_ids):
                    continue
                if row.get("status") not in {None, "ready"}:
                    continue
                detail = meeting_repo.detail(mid)
                if not detail:
                    continue
                m_title = detail.get("meeting", {}).get("title") or mid
                for seg in detail.get("segments") or []:
                    sid = int(seg.get("id") or 0)
                    key = (mid, sid)
                    if key not in candidates and str(seg.get("text") or "").strip():
                        candidates[key] = {
                            "meeting_id": mid,
                            "meeting_title": m_title,
                            "segment_id": sid,
                            "start_time": seg.get("start_time", 0.0),
                            "person_name": seg.get("person_name"),
                            "speaker_label": seg.get("speaker_label"),
                            "text": seg.get("text"),
                        }
        except Exception:
            pass

    if not candidates:
        return []

    q_vec = _char_ngrams(question)
    scored: list[tuple[float, dict[str, Any]]] = []
    for item in candidates.values():
        text = str(item.get("text") or "")
        title = str(item.get("meeting_title") or "")
        score = _score_hit(text, title, terms, q_vec)
        if score <= 0.15:
            continue
        scored.append((score, item))

    scored.sort(key=lambda pair: (-pair[0], -float(pair[1].get("start_time") or 0.0)))

    citations: list[dict[str, Any]] = []
    for _, item in scored[:limit]:
        speaker = item.get("person_name") or item.get("speaker_label") or "Speaker"
        citations.append(
            {
                "meeting_id": item["meeting_id"],
                "meeting_title": item.get("meeting_title") or item["meeting_id"],
                "segment_id": item.get("segment_id"),
                "start_time": float(item.get("start_time") or 0.0),
                "speaker_name": speaker,
                "text": str(item.get("text") or "").strip(),
            }
        )
    return citations


def _extractive_answer(question: str, citations: list[dict[str, Any]]) -> str:
    lines = [f"根据本地会议检索，找到 {len(citations)} 条与“{question}”最相关的记录："]
    for idx, c in enumerate(citations, start=1):
        ts = _fmt_timestamp(c["start_time"])
        lines.append(
            f"{idx}. 【{c['meeting_title']} @ {ts}】{c['speaker_name']}：{c['text']}"
        )
    return "\n".join(lines)


async def ask_across_meetings(
    meeting_repo: Any,
    gateway: Any,
    *,
    question: str,
    meeting_ids: list[str] | None = None,
    limit: int = 8,
) -> dict[str, Any]:
    """Answer a question across meetings using retrieved citations and optional LLM."""
    q = (question or "").strip()
    citations = retrieve_relevant_citations(
        meeting_repo, question=q, meeting_ids=meeting_ids, limit=limit
    )
    if not citations:
        return {
            "question": q,
            "answer": "未在历史会议中找到与该问题直接相关的转写片段。",
            "source": "extractive",
            "citations": [],
        }

    if gateway is not None and getattr(gateway.config, "enabled", False):
        context_lines = []
        for idx, c in enumerate(citations, start=1):
            ts = _fmt_timestamp(c["start_time"])
            context_lines.append(
                f"[{idx}] 《{c['meeting_title']}》 @ {ts} ({c['speaker_name']}): {c['text']}"
            )
        prompt = (
            "你是一个严谨的会议知识助手。请仅基于下面提供的会议转写片段回答问题，"
            "并在关键结论后用 [编号] 标注来源；如果片段信息不足，请如实说明。\n\n"
            f"问题：{q}\n\n"
            "相关会议片段：\n"
            + "\n".join(context_lines)
        )
        try:
            if getattr(gateway.config, "mock", False):
                return {
                    "question": q,
                    "answer": f"[Mock LLM] {_extractive_answer(q, citations[:3])}",
                    "source": "llm",
                    "citations": citations,
                }
            if await gateway.is_available():
                answer = await gateway._call_llm(prompt)
                if answer and answer.strip():
                    return {
                        "question": q,
                        "answer": answer.strip(),
                        "source": "llm",
                        "citations": citations,
                    }
        except Exception:
            pass

    return {
        "question": q,
        "answer": _extractive_answer(q, citations),
        "source": "extractive",
        "citations": citations,
    }
