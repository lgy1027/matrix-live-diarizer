"""Lightweight speaker-embedding audio front-end (DC removal, high-pass, loudness norm, optional DeepFilterNet)."""

from __future__ import annotations

import logging
import numpy as np

logger = logging.getLogger(__name__)

_DF_STATE: dict[str, object] = {"checked": False, "model": None, "df_state": None}


def _try_deepfilter(audio: np.ndarray, sample_rate: int) -> np.ndarray | None:
    """Optionally run DeepFilterNet if installed in the environment."""
    if not _DF_STATE["checked"]:
        _DF_STATE["checked"] = True
        try:
            from df.enhance import init_df  # type: ignore

            model, df_state, _ = init_df()
            _DF_STATE["model"] = model
            _DF_STATE["df_state"] = df_state
            logger.info("[PREPROCESS] DeepFilterNet 已加载，启用端侧降噪增强")
        except Exception:
            _DF_STATE["model"] = None
            _DF_STATE["df_state"] = None
    model = _DF_STATE.get("model")
    df_state = _DF_STATE.get("df_state")
    if model is None or df_state is None:
        return None
    try:
        import torch
        from df.enhance import enhance  # type: ignore

        tensor = torch.from_numpy(np.asarray(audio, dtype=np.float32)).unsqueeze(0)
        enhanced = enhance(model, df_state, tensor)
        return enhanced.squeeze(0).detach().cpu().numpy().astype(np.float32)
    except Exception:
        return None


def _highpass_80hz(audio: np.ndarray, sample_rate: int) -> np.ndarray:
    """Single-pole IIR high-pass filter (~80 Hz) removing DC drift and room rumble."""
    if len(audio) < 4 or sample_rate <= 0:
        return audio
    rc = 1.0 / (2.0 * np.pi * 80.0)
    dt = 1.0 / float(sample_rate)
    alpha = rc / (rc + dt)
    out = np.empty_like(audio, dtype=np.float32)
    out[0] = audio[0]
    # Vectorized via scipy if available, else fast Python/numpy fallback.
    try:
        from scipy.signal import lfilter  # type: ignore

        b = np.array([alpha, -alpha], dtype=np.float32)
        a = np.array([1.0, -alpha], dtype=np.float32)
        return lfilter(b, a, audio).astype(np.float32)
    except Exception:
        y_prev = float(audio[0])
        x_prev = float(audio[0])
        for i in range(1, len(audio)):
            x_cur = float(audio[i])
            y_cur = alpha * (y_prev + x_cur - x_prev)
            out[i] = y_cur
            y_prev = y_cur
            x_prev = x_cur
        return out


def normalize_for_speaker_embedding(
    audio: np.ndarray,
    sample_rate: int = 16000,
    *,
    target_rms: float = 0.08,
    use_deepfilter: bool = False,
) -> np.ndarray:
    """Clean and loudness-normalize audio before speaker embedding extraction.

    Removes DC offset and sub-80Hz rumble, applies optional DeepFilterNet when
    explicitly enabled and installed, and normalizes RMS loudness so quiet or
    clipped segments produce consistent speaker embeddings.
    """
    arr = np.asarray(audio, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return arr

    # Remove DC offset and low-frequency rumble.
    arr = arr - float(np.mean(arr))
    arr = _highpass_80hz(arr, sample_rate)

    if use_deepfilter:
        enhanced = _try_deepfilter(arr, sample_rate)
        if enhanced is not None and enhanced.size == arr.size:
            arr = enhanced

    # Normalize RMS to target_rms (~-22 dBFS) with peak protection.
    rms = float(np.sqrt(np.mean(arr * arr)))
    if rms > 1e-5:
        gain = min(max(target_rms / rms, 0.2), 8.0)
        arr = arr * gain
        peak = float(np.max(np.abs(arr)))
        if peak > 0.98:
            arr = arr * (0.98 / peak)
    return arr.astype(np.float32, copy=False)
