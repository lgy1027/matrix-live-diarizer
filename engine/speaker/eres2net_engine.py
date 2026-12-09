"""ERes2NetV2 声纹引擎

模型: iic/speech_eres2netv2_sv_zh-cn_16k-common
EER: 0.61% (VoxCeleb), 6.14% (CNCeleb)
"""
from engine.speaker.base_engine import BaseSpeakerEngine


class ERes2NetEngine(BaseSpeakerEngine):
    """ERes2NetV2 声纹引擎 - 继承基类"""

    SMOOTHING_EXPONENTIAL = True
    # (reliable_low, reliable_high, unreliable_low, unreliable_high)
    THRESHOLD_PROFILE = (0.38, 0.48, 0.48, 0.58)

    def __init__(self):
        self._init_modelscope_runtime(
            engine_key="eres2net",
            model_id="iic/speech_eres2netv2_sv_zh-cn_16k-common",
            local_subdir="eres2net",
            collection_name="speaker_fingerprints_eres2net",
            engine_name="ERes2NetV2",
        )

    @property
    def _model_name(self) -> str:
        return "ERes2NetV2"

    def extract_feat(self, audio_data):
        return self._extract_modelscope_feat(audio_data)
