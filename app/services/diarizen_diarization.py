"""Optional DiariZen offline speaker diarization provider (WavLM + Conformer + VBx)."""

from __future__ import annotations

import logging
import os
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

SpeakerTurn = tuple[float, float, str]
DEFAULT_DIARIZEN_MODEL = "BUT-FIT/diarizen-wavlm-large-s80-md"


class DiariZenDiarizer:
    """Lazy-loading wrapper around DiariZenPipeline when installed."""

    def __init__(self, model_id: str | None = None) -> None:
        self.model_id = (model_id or os.environ.get("DIARIZEN_MODEL_ID") or DEFAULT_DIARIZEN_MODEL).strip()
        self._pipeline: Any = None
        self.last_error: str | None = None

    @property
    def enabled(self) -> bool:
        try:
            import importlib.util

            return importlib.util.find_spec("diarizen") is not None
        except Exception:
            return False

    def _load(self) -> Any:
        if self._pipeline is not None:
            return self._pipeline
        from diarizen.pipelines.inference import DiariZenPipeline  # type: ignore

        self._pipeline = DiariZenPipeline.from_pretrained(self.model_id)
        return self._pipeline

    def diarize(
        self,
        audio_path: str,
        *,
        waveform: np.ndarray | None = None,
        sample_rate: int = 16000,
    ) -> list[SpeakerTurn]:
        if not self.enabled:
            self.last_error = "diarizen 未安装（可选高阶分离后端）"
            return []
        try:
            pipeline = self._load()
            result = pipeline(audio_path)
            turns: list[SpeakerTurn] = []
            if hasattr(result, "itertracks"):
                for segment, _, label in result.itertracks(yield_label=True):
                    st = float(segment.start)
                    et = float(segment.end)
                    if et > st:
                        turns.append((st, et, str(label)))
            elif isinstance(result, list):
                for item in result:
                    if len(item) >= 3 and float(item[1]) > float(item[0]):
                        turns.append((float(item[0]), float(item[1]), str(item[2])))
            turns.sort(key=lambda item: (item[0], item[1]))
            return turns
        except Exception as exc:
            self.last_error = str(exc)[:500]
            logger.warning("[DIARIZEN] 说话人分离失败: %s", exc)
            return []


_DIARIZEN_SINGLETON: DiariZenDiarizer | None = None


def get_diarizen_diarizer() -> DiariZenDiarizer:
    global _DIARIZEN_SINGLETON
    if _DIARIZEN_SINGLETON is None:
        _DIARIZEN_SINGLETON = DiariZenDiarizer()
    return _DIARIZEN_SINGLETON
