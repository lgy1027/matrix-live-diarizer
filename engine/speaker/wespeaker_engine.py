"""Wespeaker ResNet34 声纹引擎

模型: iic/speech_resnet34_sv_zh-cn_3dspeaker_16k
EER: 1.05% (VoxCeleb), 6.92% (CNCeleb)
"""
from engine.speaker.base_engine import BaseSpeakerEngine


class WespeakerEngine(BaseSpeakerEngine):
    """Wespeaker ResNet34 声纹引擎 - 继承基类"""

    SMOOTHING_EXPONENTIAL = True
    # (reliable_low, reliable_high, unreliable_low, unreliable_high)
    THRESHOLD_PROFILE = (0.44, 0.54, 0.54, 0.64)

    def __init__(self):
        self._init_modelscope_runtime(
            engine_key="wespeaker",
            model_id="iic/speech_resnet34_sv_zh-cn_3dspeaker_16k",
            local_subdir="wespeaker",
            collection_name="speaker_fingerprints_wespeaker",
            engine_name="Wespeaker",
        )

    @property
    def _model_name(self) -> str:
        return "Wespeaker"

    def extract_feat(self, audio_data):
        return self._extract_modelscope_feat(audio_data)
