"""声纹识别引擎模块"""
from .speaker_factory import (
    SPEAKER_REGISTRY,
    get_speaker_engine,
    get_engine_info,
    get_all_engines,
    ENGINE_CONFIG,
    register_speaker_provider,
)

__all__ = [
    'SPEAKER_REGISTRY',
    'get_speaker_engine',
    'get_engine_info', 
    'get_all_engines',
    'ENGINE_CONFIG',
    'register_speaker_provider',
]
