"""Zero-token local offline speaker diarization via VAD + speaker embeddings + AHC."""
from __future__ import annotations

import logging
from typing import Callable

import numpy as np

from engine.plugins import ProviderRegistry, ProviderSpec

logger = logging.getLogger("Matrix_Diarization")

SpeakerTurn = tuple[float, float, str]


def _detect_with_silero_vad(
    samples: np.ndarray,
    sample_rate: int,
    vad_model: object,
    *,
    min_speech_sec: float,
    max_silence_bridge_sec: float,
    threshold: float = 0.5,
) -> list[tuple[float, float]] | None:
    """Use a loaded Silero VAD model when available; return None on failure."""
    if vad_model is None or sample_rate != 16000:
        return None
    try:
        import torch

        frame_len = 512
        n_frames = samples.size // frame_len
        if n_frames == 0:
            return []
        if hasattr(vad_model, "reset_states"):
            vad_model.reset_states()
        with torch.no_grad():
            if hasattr(vad_model, "audio_forward"):
                wav = torch.from_numpy(
                    np.ascontiguousarray(samples[: n_frames * frame_len], dtype=np.float32)
                ).unsqueeze(0)
                probs = vad_model.audio_forward(wav, 16000).squeeze(0).cpu().numpy()
                voiced = np.asarray(probs[:n_frames], dtype=np.float32) >= threshold
            else:
                voiced = np.zeros(n_frames, dtype=bool)
                for idx in range(n_frames):
                    chunk = torch.from_numpy(
                        samples[idx * frame_len : (idx + 1) * frame_len]
                    ).unsqueeze(0)
                    prob = float(vad_model(chunk, 16000).item())
                    voiced[idx] = prob >= threshold
        return _frames_to_regions(
            voiced,
            frame_sec=frame_len / float(sample_rate),
            min_speech_sec=min_speech_sec,
            max_silence_bridge_sec=max_silence_bridge_sec,
        )
    except Exception:
        logger.debug("[LocalDiarizer] Silero-VAD 失败，回退能量 VAD", exc_info=True)
        return None


def _frames_to_regions(
    voiced: np.ndarray,
    *,
    frame_sec: float,
    min_speech_sec: float,
    max_silence_bridge_sec: float,
) -> list[tuple[float, float]]:
    bridge_frames = max(0, int(round(max_silence_bridge_sec / max(frame_sec, 1e-4))))
    if bridge_frames > 0 and voiced.any():
        gap = 0
        in_speech = False
        for idx in range(len(voiced)):
            if voiced[idx]:
                if in_speech and 0 < gap <= bridge_frames:
                    voiced[idx - gap : idx] = True
                in_speech = True
                gap = 0
            elif in_speech:
                gap += 1

    regions: list[tuple[float, float]] = []
    start_idx: int | None = None
    for idx, active in enumerate(voiced):
        if active and start_idx is None:
            start_idx = idx
        elif not active and start_idx is not None:
            dur = (idx - start_idx) * frame_sec
            if dur >= min_speech_sec:
                regions.append((start_idx * frame_sec, idx * frame_sec))
            start_idx = None
    if start_idx is not None:
        dur = (len(voiced) - start_idx) * frame_sec
        if dur >= min_speech_sec:
            regions.append((start_idx * frame_sec, len(voiced) * frame_sec))
    return regions


def detect_speech_regions(
    waveform: np.ndarray,
    sample_rate: int,
    *,
    min_speech_sec: float = 0.4,
    max_silence_bridge_sec: float = 0.3,
    vad_model: object | None = None,
) -> list[tuple[float, float]]:
    """Detect speech intervals using Silero-VAD when available or adaptive RMS."""
    samples = np.asarray(waveform, dtype=np.float32).reshape(-1)
    if sample_rate <= 0 or samples.size == 0:
        return []

    silero_regions = _detect_with_silero_vad(
        samples,
        sample_rate,
        vad_model,
        min_speech_sec=min_speech_sec,
        max_silence_bridge_sec=max_silence_bridge_sec,
    )
    if silero_regions is not None:
        return silero_regions

    frame_len = max(1, int(sample_rate * 0.02))
    n_frames = samples.size // frame_len
    if n_frames == 0:
        rms = float(np.sqrt(np.mean(np.square(samples, dtype=np.float64))))
        return [(0.0, samples.size / sample_rate)] if rms >= 0.006 else []

    frames = samples[: n_frames * frame_len].reshape(n_frames, frame_len)
    frame_rms = np.sqrt(np.mean(np.square(frames, dtype=np.float64), axis=1))
    noise_floor = float(np.percentile(frame_rms, 15))
    peak_rms = float(np.percentile(frame_rms, 95))
    if peak_rms < 0.005:
        return []
    threshold = max(0.006, min(0.035, max(noise_floor * 2.5, peak_rms * 0.15)))
    voiced = frame_rms >= threshold
    return _frames_to_regions(
        voiced,
        frame_sec=frame_len / float(sample_rate),
        min_speech_sec=min_speech_sec,
        max_silence_bridge_sec=max_silence_bridge_sec,
    )


def _spectral_cluster(
    normed: np.ndarray, *, max_speakers: int = 8, single_speaker_threshold: float = 0.42
) -> list[int]:
    """Pure-NumPy normalized spectral clustering with Eigen-Gap K estimation."""
    n = len(normed)
    if n <= 2:
        return cluster_embeddings(normed, distance_threshold=single_speaker_threshold, method="ahc")
    sim = np.clip(normed @ normed.T, 0.0, 1.0)
    if float(1.0 - sim.min()) <= single_speaker_threshold:
        return [0] * n
    np.fill_diagonal(sim, 0.0)
    deg = np.maximum(sim.sum(axis=1), 1e-8)
    inv_sqrt_deg = np.diag(1.0 / np.sqrt(deg))
    laplacian = np.eye(n) - inv_sqrt_deg @ sim @ inv_sqrt_deg
    eigvals, eigvecs = np.linalg.eigh(laplacian)
    k_max = min(max_speakers, max(2, n // 2))
    gaps = np.diff(eigvals[: k_max + 1])
    k = int(np.argmax(gaps[1:]) + 2) if len(gaps) > 1 else 2

    features = eigvecs[:, :k]
    row_norms = np.linalg.norm(features, axis=1, keepdims=True)
    features = features / np.maximum(row_norms, 1e-8)

    # Deterministic farthest-first initialization + 15 Lloyd iterations.
    centers = [features[0]]
    for _ in range(1, k):
        dists = np.min([np.sum((features - c) ** 2, axis=1) for c in centers], axis=0)
        centers.append(features[int(np.argmax(dists))])
    centroids = np.stack(centers)
    raw_labels = np.zeros(n, dtype=np.int64)
    for _ in range(15):
        dists = np.sum((features[:, None, :] - centroids[None, :, :]) ** 2, axis=2)
        new_labels = np.argmin(dists, axis=1)
        if np.array_equal(new_labels, raw_labels):
            break
        raw_labels = new_labels
        for cid in range(k):
            mask = raw_labels == cid
            if mask.any():
                centroids[cid] = features[mask].mean(axis=0)

    mapping: dict[int, int] = {}
    ordered: list[int] = []
    for lbl in raw_labels:
        ilbl = int(lbl)
        if ilbl not in mapping:
            mapping[ilbl] = len(mapping)
        ordered.append(mapping[ilbl])
    return ordered


def cluster_embeddings(
    embeddings: np.ndarray,
    *,
    distance_threshold: float = 0.42,
    method: str = "ahc",
) -> list[int]:
    """Cluster L2-normalized embeddings with cosine AHC or spectral clustering."""
    n = len(embeddings)
    if n == 0:
        return []
    if n == 1:
        return [0]

    norms = np.linalg.norm(embeddings, axis=1, keepdims=True)
    normed = embeddings / np.maximum(norms, 1e-8)
    if method == "spectral":
        return _spectral_cluster(normed, single_speaker_threshold=distance_threshold)
    sim = np.clip(normed @ normed.T, -1.0, 1.0)
    dist_matrix = np.maximum(0.0, 1.0 - sim)

    # Vectorized O(N^2) average-linkage (UPGMA) agglomerative clustering.
    dmat = dist_matrix.astype(np.float64, copy=True)
    np.fill_diagonal(dmat, np.inf)
    sizes = np.ones(n, dtype=np.int64)
    active = np.ones(n, dtype=bool)
    members: list[list[int]] = [[i] for i in range(n)]

    for _ in range(n - 1):
        flat_idx = int(np.argmin(dmat))
        i, j = divmod(flat_idx, n)
        best_dist = float(dmat[i, j])
        if not np.isfinite(best_dist) or best_dist > distance_threshold:
            break
        if i > j:
            i, j = j, i
        si, sj = int(sizes[i]), int(sizes[j])
        merged_row = (si * dmat[i] + sj * dmat[j]) / (si + sj)
        merged_row[i] = np.inf
        merged_row[j] = np.inf
        dmat[i, :] = merged_row
        dmat[:, i] = merged_row
        dmat[j, :] = np.inf
        dmat[:, j] = np.inf
        sizes[i] = si + sj
        active[j] = False
        members[i].extend(members[j])
        members[j] = []

    clusters = [members[idx] for idx in range(n) if active[idx]]
    clusters.sort(key=min)
    labels = [0] * n
    for cluster_id, group in enumerate(clusters):
        for idx in group:
            labels[idx] = cluster_id
    return labels


def smooth_speaker_labels(
    labels: list[int],
    embeddings: np.ndarray,
    *,
    min_neighbor_sim: float = 0.35,
) -> list[int]:
    """Eliminate single-window speaker flicker sandwiched between identical neighbors."""
    n = len(labels)
    if n < 3 or embeddings.shape[0] != n:
        return list(labels)
    out = list(labels)
    centroids: dict[int, np.ndarray] = {}
    for lbl in set(out):
        idx = [k for k, v in enumerate(out) if v == lbl]
        mean = np.mean(embeddings[idx], axis=0)
        norm = float(np.linalg.norm(mean))
        if norm > 1e-6:
            centroids[lbl] = mean / norm
    for i in range(1, n - 1):
        left, cur, right = out[i - 1], out[i], out[i + 1]
        if left == right and cur != left:
            c = centroids.get(left)
            if c is not None and float(np.dot(embeddings[i], c)) >= min_neighbor_sim:
                out[i] = left
    return out


def absorb_micro_turns(
    turns: list[SpeakerTurn],
    *,
    min_turn_sec: float = 0.9,
    max_gap_sec: float = 0.6,
) -> list[SpeakerTurn]:
    """Merge isolated sub-second filler turns back into surrounding same-speaker turns."""
    if len(turns) < 3:
        return turns
    out: list[SpeakerTurn] = [turns[0]]
    i = 1
    while i < len(turns) - 1:
        p_start, p_end, p_spk = out[-1]
        c_start, c_end, c_spk = turns[i]
        n_start, n_end, n_spk = turns[i + 1]
        if (
            c_spk != p_spk
            and p_spk == n_spk
            and (c_end - c_start) < min_turn_sec
            and (c_start - p_end) <= max_gap_sec
            and (n_start - c_end) <= max_gap_sec
        ):
            out[-1] = (p_start, max(p_end, n_end), p_spk)
            i += 2
            continue
        out.append(turns[i])
        i += 1
    if i == len(turns) - 1:
        out.append(turns[-1])
    return out


class LocalClusteringDiarizer:
    """Offline speaker diarizer using local VAD + speaker embeddings + AHC."""

    def __init__(
        self,
        extract_fn: Callable[[np.ndarray], tuple[np.ndarray | None, float]] | None = None,
        *,
        extract_batch_fn: Callable[[list[np.ndarray]], list[tuple[np.ndarray | None, float]]] | None = None,
        vad_model: object | None = None,
        window_sec: float = 1.5,
        hop_sec: float = 0.75,
        distance_threshold: float = 0.42,
        merge_gap_sec: float = 0.5,
    ) -> None:
        self._extract_fn = extract_fn
        self._extract_batch_fn = extract_batch_fn
        self._vad_model = vad_model
        self.window_sec = window_sec
        self.hop_sec = hop_sec
        self.distance_threshold = distance_threshold
        self.merge_gap_sec = merge_gap_sec
        self.last_error: str | None = None

    @property
    def enabled(self) -> bool:
        return self._extract_fn is not None or self._extract_batch_fn is not None

    def diarize_waveform(
        self, waveform: np.ndarray, sample_rate: int = 16000
    ) -> list[SpeakerTurn]:
        if not self.enabled:
            self.last_error = "声纹特征提取器未初始化"
            return []
        samples = np.asarray(waveform, dtype=np.float32).reshape(-1)
        if samples.size == 0 or sample_rate <= 0:
            return []

        regions = detect_speech_regions(samples, sample_rate, vad_model=self._vad_model)
        if not regions:
            return []

        candidate_windows: list[tuple[float, float]] = []
        candidate_chunks: list[np.ndarray] = []
        for r_start, r_end in regions:
            r_dur = r_end - r_start
            if r_dur <= self.window_sec:
                win_list = [(r_start, r_end)]
            else:
                win_list = []
                cur = r_start
                while cur + 0.5 <= r_end:
                    w_end = min(r_end, cur + self.window_sec)
                    win_list.append((cur, w_end))
                    if w_end >= r_end:
                        break
                    cur += self.hop_sec
            for w_start, w_end in win_list:
                s_idx = max(0, int(w_start * sample_rate))
                e_idx = min(samples.size, int(w_end * sample_rate))
                if e_idx - s_idx < int(0.4 * sample_rate):
                    continue
                candidate_windows.append((w_start, w_end))
                candidate_chunks.append(samples[s_idx:e_idx])

        if not candidate_chunks:
            return []

        if self._extract_batch_fn is not None:
            raw_results = self._extract_batch_fn(candidate_chunks)
        else:
            raw_results = [self._extract_fn(chunk) for chunk in candidate_chunks]

        windows: list[tuple[float, float]] = []
        vectors: list[np.ndarray] = []
        for win, res in zip(candidate_windows, raw_results):
            emb = res[0] if isinstance(res, tuple) else res
            if emb is None:
                continue
            vec = np.asarray(emb, dtype=np.float32).reshape(-1)
            norm = float(np.linalg.norm(vec))
            if not np.isfinite(vec).all() or norm <= 1e-6:
                continue
            windows.append(win)
            vectors.append(vec / norm)

        if not windows:
            return []

        method = "spectral" if len(vectors) >= 6 else "ahc"
        mat = np.stack(vectors)
        labels = cluster_embeddings(
            mat, distance_threshold=self.distance_threshold, method=method
        )
        labels = smooth_speaker_labels(labels, mat)
        turns: list[SpeakerTurn] = []
        for (w_start, w_end), lbl in zip(windows, labels):
            spk = f"SPEAKER_{lbl:02d}"
            if turns and turns[-1][2] == spk and w_start <= turns[-1][1] + self.merge_gap_sec:
                prev_start, prev_end, _ = turns[-1]
                turns[-1] = (prev_start, max(prev_end, w_end), spk)
            else:
                turns.append((w_start, w_end, spk))
        return absorb_micro_turns(turns, min_turn_sec=0.9, max_gap_sec=self.merge_gap_sec)


DIARIZER_REGISTRY = ProviderRegistry(
    kind="Diarizer",
    entry_point_group="matrix_diarizer.diarizer",
)


def _create_pyannote_diarizer():
    from app.services.pyannote_diarization import get_pyannote_diarizer

    return get_pyannote_diarizer()


def _register_builtin_diarizers() -> None:
    DIARIZER_REGISTRY.register(
        ProviderSpec(
            key="pyannote",
            metadata={"name": "pyannote community-1", "requires_token": True},
            factory=_create_pyannote_diarizer,
            aliases=("community-1", "community_1"),
            source="builtin",
        )
    )
    DIARIZER_REGISTRY.register(
        ProviderSpec(
            key="local_clustering",
            metadata={"name": "Local Embedding + AHC", "requires_token": False},
            factory=LocalClusteringDiarizer,
            aliases=("local", "ahc"),
            source="builtin",
        )
    )


_register_builtin_diarizers()
