"""Conservative matching of meeting embeddings to user-confirmed people."""
from __future__ import annotations
from dataclasses import dataclass

import numpy as np

# "强样本"判定门槛:质量分与有效语音时长同时达标才算一个可用于自动匹配的样本。
# people.py 注册声样后用同一对常量算 auto_match_eligible,与下方 strong_sample 统计保持一致。
STRONG_SAMPLE_MIN_QUALITY = 0.6
STRONG_SAMPLE_MIN_SPEECH_SEC = 3.0


def apply_snorm(
    raw_score: float,
    probe_cohort_scores: np.ndarray | list[float] | None,
    enroll_cohort_scores: np.ndarray | list[float] | None,
) -> float:
    """Symmetric Score Normalization (S-Norm) for cross-device calibration."""
    if not probe_cohort_scores or not enroll_cohort_scores:
        return raw_score
    p = np.asarray(probe_cohort_scores, dtype=np.float32)
    e = np.asarray(enroll_cohort_scores, dtype=np.float32)
    if p.size < 2 or e.size < 2:
        return raw_score
    p_std = max(float(np.std(p)), 1e-4)
    e_std = max(float(np.std(e)), 1e-4)
    z_probe = (raw_score - float(np.mean(p))) / p_std
    z_enroll = (raw_score - float(np.mean(e))) / e_std
    return 0.5 * (z_probe + z_enroll)


_COHORT_CACHE: dict[tuple[int, int], np.ndarray] = {}


def default_impostor_cohort(dim: int, count: int = 32) -> np.ndarray:
    """Deterministic unit-sphere background cohort for Adaptive S-Norm."""
    key = (int(dim), int(count))
    cached = _COHORT_CACHE.get(key)
    if cached is not None:
        return cached
    rng = np.random.default_rng(20260401 + int(dim))
    mat = rng.standard_normal((count, dim)).astype(np.float32)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    mat = mat / np.maximum(norms, 1e-8)
    _COHORT_CACHE[key] = mat
    return mat


def adaptive_snorm(
    raw_score: float,
    probe_unit: np.ndarray,
    enroll_unit: np.ndarray,
    cohort: np.ndarray | None = None,
    *,
    top_k: int = 16,
) -> float:
    """Adaptive S-Norm (AS-Norm) selecting top-k closest impostors per trial."""
    mat = cohort if cohort is not None and len(cohort) >= 4 else default_impostor_cohort(probe_unit.size)
    if mat.shape[1] != probe_unit.size:
        return raw_score
    p_scores = np.sort(mat @ probe_unit)[-min(top_k, len(mat)) :]
    e_scores = np.sort(mat @ enroll_unit)[-min(top_k, len(mat)) :]
    return apply_snorm(raw_score, p_scores.tolist(), e_scores.tolist())


def _build_sub_prototypes(
    vecs: np.ndarray,
    weights: np.ndarray,
    *,
    merge_cos: float = 0.72,
    max_prototypes: int = 3,
) -> list[np.ndarray]:
    """Group multi-device enrollment samples into up to `max_prototypes` sub-centroids."""
    clusters: list[tuple[np.ndarray, float]] = []
    for vec, w in zip(vecs, weights):
        weight = float(w)
        best_idx = -1
        best_sim = -1.0
        for idx, (c_vec, _) in enumerate(clusters):
            sim = float(np.dot(vec, c_vec))
            if sim > best_sim:
                best_sim = sim
                best_idx = idx
        if best_idx >= 0 and (best_sim >= merge_cos or len(clusters) >= max_prototypes):
            prev_vec, prev_w = clusters[best_idx]
            total_w = prev_w + weight
            merged = (prev_vec * prev_w + vec * weight) / max(total_w, 1e-8)
            m_norm = float(np.linalg.norm(merged))
            if m_norm > 1e-8:
                clusters[best_idx] = (merged / m_norm, total_w)
        else:
            clusters.append((vec, weight))
    return [c[0] for c in clusters]


@dataclass(frozen=True)
class IdentityMatchDecision:
    person_id: str | None
    score: float
    status: str


def _rank_people_with_entries(
    embedding: np.ndarray,
    samples: list[dict],
    *,
    model_id: str | None = None,
) -> tuple[list[tuple[str, float]], dict[str, list[tuple[np.ndarray, float, float, bool]]]]:
    if not samples:
        return [], {}
    current = np.asarray(embedding, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(current))
    if not current.size or norm <= 1e-8 or not np.isfinite(current).all():
        return [], {}
    if model_id is None:
        candidate_model_ids = {
            str(sample.get("model_id"))
            for sample in samples
            if sample.get("model_id")
        }
        if len(candidate_model_ids) != 1:
            return [], {}
        model_id = candidate_model_ids.pop()
    current_unit = current / norm
    per_person: dict[str, list[tuple[np.ndarray, float, float, bool]]] = {}
    for sample in samples:
        sample_model_id = sample.get("model_id")
        if not sample_model_id or sample_model_id != model_id:
            continue
        raw = sample.get("embedding")
        if not raw:
            continue
        known = np.frombuffer(raw, dtype=np.float32)
        if known.size != current.size or not np.isfinite(known).all():
            continue
        known_norm = float(np.linalg.norm(known))
        if known_norm <= 1e-8:
            continue
        known_unit = known / known_norm
        score = float(np.dot(current_unit, known_unit))
        quality = float(sample.get("quality_score") or 0.7)
        speech_sec = float(sample.get("effective_speech_sec") or 3.0)
        weight = max(0.25, min(1.0, quality)) * min(2.0, max(0.5, speech_sec / 3.0))
        is_strong = (
            float(sample.get("quality_score") or 0.0) >= STRONG_SAMPLE_MIN_QUALITY
            and float(sample.get("effective_speech_sec") or 0.0) >= STRONG_SAMPLE_MIN_SPEECH_SEC
        )
        per_person.setdefault(sample["person_id"], []).append((known_unit, weight, score, is_strong))
    if not per_person:
        return [], {}

    def _person_score(entries: list[tuple[np.ndarray, float, float, bool]]) -> float:
        if len(entries) == 1:
            return entries[0][2]
        vecs = np.stack([item[0] for item in entries])
        weights = np.array([item[1] for item in entries], dtype=np.float32)
        centroid = np.average(vecs, axis=0, weights=weights)
        c_norm = float(np.linalg.norm(centroid))
        centroid_score = (
            float(np.dot(current_unit, centroid / c_norm)) if c_norm > 1e-8 else 0.0
        )
        top_k = sorted((item[2] for item in entries), reverse=True)[:2]
        top_k_score = sum(top_k) / len(top_k)
        base_score = 0.55 * centroid_score + 0.45 * top_k_score
        if len(entries) >= 3:
            protos = _build_sub_prototypes(vecs, weights)
            best_proto = max(float(np.dot(current_unit, p)) for p in protos)
            return max(base_score, 0.65 * best_proto + 0.35 * top_k_score)
        return base_score

    ranked = sorted(
        ((person_id, _person_score(entries)) for person_id, entries in per_person.items()),
        key=lambda item: item[1], reverse=True,
    )
    return ranked, per_person


def _rank_people(
    embedding: np.ndarray,
    samples: list[dict],
    *,
    model_id: str | None = None,
) -> list[tuple[str, float]]:
    ranked, _ = _rank_people_with_entries(embedding, samples, model_id=model_id)
    return ranked


def _select_from_ranked(
    ranked: list[tuple[str, float]], *, threshold: float, margin: float
) -> tuple[str | None, float]:
    if not ranked:
        return None, 0.0
    person_id, score = ranked[0]
    runner_up = ranked[1][1] if len(ranked) > 1 else -1.0
    if score < threshold or score - runner_up < margin:
        return None, score
    return person_id, score


def match_person(
    embedding: np.ndarray,
    samples: list[dict],
    *,
    threshold: float = 0.55,
    margin: float = 0.03,
    model_id: str | None = None,
) -> tuple[str | None, float]:
    """Return an identity *suggestion*, never an automatic confirmation.

    Only samples carrying the exact same embedding compatibility identity are
    considered. The caller must persist the result as an unconfirmed suggestion
    and require a person to confirm it.
    """
    ranked = _rank_people(embedding, samples, model_id=model_id)
    return _select_from_ranked(ranked, threshold=threshold, margin=margin)


def _person_similarity(
    query_unit: np.ndarray,
    entries: list[tuple[np.ndarray, float, float, bool]] | list[tuple[np.ndarray, float]],
) -> float:
    if len(entries) == 1:
        return float(np.dot(query_unit, entries[0][0]))
    vecs = np.stack([item[0] for item in entries])
    weights = np.array([item[1] for item in entries], dtype=np.float32)
    centroid = np.average(vecs, axis=0, weights=weights)
    c_norm = float(np.linalg.norm(centroid))
    centroid_score = float(np.dot(query_unit, centroid / c_norm)) if c_norm > 1e-8 else 0.0
    top_k = sorted((float(np.dot(query_unit, item[0])) for item in entries), reverse=True)[:2]
    top_k_score = sum(top_k) / len(top_k)
    base_score = 0.55 * centroid_score + 0.45 * top_k_score
    if len(entries) >= 3:
        protos = _build_sub_prototypes(vecs, weights)
        best_proto = max(float(np.dot(query_unit, p)) for p in protos)
        return max(base_score, 0.65 * best_proto + 0.35 * top_k_score)
    return base_score


def classify_person_match(
    embedding: np.ndarray,
    samples: list[dict],
    *,
    model_id: str,
    speech_duration: float,
    suggestion_threshold: float,
    suggestion_margin: float,
    auto_threshold: float,
    auto_margin: float,
    min_auto_samples: int = 2,
    min_auto_speech_sec: float = 5.0,
    meeting_cohort_vectors: list[np.ndarray] | None = None,
) -> IdentityMatchDecision:
    """Classify a compatible voice match without treating weak evidence as identity.

    A suggestion needs one accepted meeting-level candidate. Automatic display
    additionally needs a stricter candidate/margin, enough aggregate speech,
    and multiple independently strong enrollment samples from that same person.
    """
    ranked, per_person = _rank_people_with_entries(embedding, samples, model_id=model_id)
    person_id, score = _select_from_ranked(
        ranked, threshold=suggestion_threshold, margin=suggestion_margin
    )
    if person_id is None:
        # 跨设备/跨麦场景下对边界分数用 S-Norm 队列校准：仅当有 >= 3 名候选人作为背景队列、
        # 原始余弦分处于临界灰度带且相对其它候选人具备显著 Margin 与高 Z-Score 时才给出建议。
        if (
            ranked
            and len(per_person) >= 3
            and ranked[0][1] >= suggestion_threshold - 0.04
        ):
            top_id, top_score = ranked[0]
            runner_up = ranked[1][1]
            if top_score - runner_up >= suggestion_margin:
                current = np.asarray(embedding, dtype=np.float32).reshape(-1)
                c_norm = float(np.linalg.norm(current))
                if c_norm > 1e-8:
                    current_unit = current / c_norm
                    centroids: dict[str, np.ndarray] = {}
                    for pid, entries in per_person.items():
                        vecs = np.stack([item[0] for item in entries])
                        weights = np.array([item[1] for item in entries], dtype=np.float32)
                        c = np.average(vecs, axis=0, weights=weights)
                        cn = float(np.linalg.norm(c))
                        if cn > 1e-8:
                            centroids[pid] = c / cn
                    top_centroid = centroids.get(top_id)
                    other_ids = [pid for pid in centroids if pid != top_id]
                    if top_centroid is not None and len(other_ids) >= 2:
                        probe_cohort = [float(np.dot(current_unit, centroids[pid])) for pid in other_ids]
                        enroll_cohort = [float(np.dot(top_centroid, centroids[pid])) for pid in other_ids]
                        z_score = apply_snorm(top_score, probe_cohort, enroll_cohort)
                        if z_score >= 2.5:
                            return IdentityMatchDecision(top_id, top_score, "suggested")
        # 本场会议内说话人队列自校准：当同一场会议中有 >= 2 个其他说话人时，
        # 若候选人相对同场其他说话人显著突出（高 Z-Score 且领先第二高说话人 >= 0.15），
        # 即使跨设备导致绝对分略低于固定阈值，也可安全给出温和建议。
        if (
            ranked
            and meeting_cohort_vectors
            and len(meeting_cohort_vectors) >= 2
            and ranked[0][1] >= max(0.45, suggestion_threshold - 0.12)
        ):
            top_id, top_score = ranked[0]
            runner_up_person = ranked[1][1] if len(ranked) > 1 else -1.0
            if top_score - runner_up_person >= suggestion_margin:
                target_entries = per_person.get(top_id, [])
                other_scores: list[float] = []
                for other_vec in meeting_cohort_vectors:
                    ov = np.asarray(other_vec, dtype=np.float32).reshape(-1)
                    onorm = float(np.linalg.norm(ov))
                    if ov.size and onorm > 1e-8 and np.isfinite(ov).all():
                        other_scores.append(_person_similarity(ov / onorm, target_entries))
                if len(other_scores) >= 2:
                    mean_other = float(np.mean(other_scores))
                    std_other = max(float(np.std(other_scores)), 0.05)
                    z_meeting = (top_score - mean_other) / std_other
                    if z_meeting >= 2.5 and (top_score - max(other_scores)) >= 0.15:
                        return IdentityMatchDecision(top_id, top_score, "suggested")
        return IdentityMatchDecision(None, score, "anonymous")

    auto_person_id, _ = _select_from_ranked(
        ranked, threshold=auto_threshold, margin=auto_margin
    )
    strong_sample_count = 0
    if auto_person_id == person_id:
        strong_sample_count = sum(
            1
            for _, _, sample_score, is_strong in per_person.get(person_id, ())
            if is_strong and sample_score >= auto_threshold
        )

    if (
        auto_person_id == person_id
        and speech_duration >= min_auto_speech_sec
        and strong_sample_count >= min_auto_samples
    ):
        return IdentityMatchDecision(person_id, score, "auto_matched")
    return IdentityMatchDecision(person_id, score, "suggested")
