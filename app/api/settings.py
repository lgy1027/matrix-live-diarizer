"""设置/存储相关端点"""
import asyncio
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

router = APIRouter()


class AsrSwitchRequest(BaseModel):
    """ASR 切换请求."""
    engine_type: str = Field(..., min_length=1, max_length=64, description="ASR 引擎类型")


class AsrSwitchResponse(BaseModel):
    success: bool
    engine_type: str
    previous_type: Optional[str] = None
    engine_info: Optional[Dict[str, Any]] = None
    already_active: bool = False
    downloaded: bool = False
    switched: bool = False
    error: Optional[str] = None


@router.get("/v1/asr/engines")
async def list_asr_engines():
    """获取 ASR 引擎列表和切换状态."""
    from engine.asr import get_asr_manager
    return get_asr_manager().get_all_engines_info()


@router.put("/v1/asr/engine", response_model=AsrSwitchResponse)
async def switch_asr_engine(body: AsrSwitchRequest, request: Request):
    """受控切换 ASR 引擎.

    下载/加载新模型期间旧 ASR 继续服务;只有新模型加载成功后才切换。
    """
    from engine.asr import get_asr_manager

    manager = get_asr_manager()
    result = await asyncio.to_thread(manager.switch_engine, body.engine_type)
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error", "ASR 切换失败"))

    new_engine = manager.get_engine()
    runtime = getattr(request.app.state, "runtime", None)
    if runtime is not None:
        runtime.set_asr(new_engine)
    # ASR 引擎统一由 runtime 管理。

    return AsrSwitchResponse(**result)


class ExternalAsrSettingsRequest(BaseModel):
    base_url: str = Field("", max_length=500)
    model: str = Field("whisper-1", min_length=1, max_length=200)
    language: str = Field("", max_length=32)
    allow_public: bool = False
    api_key: Optional[str] = Field(None, max_length=500)
    clear_api_key: bool = False


@router.get("/v1/asr/external/settings")
def get_external_asr_settings(request: Request):
    from engine.asr.external_http_engine import get_external_asr_config

    repo = getattr(request.app.state, "settings_repo", None)
    cfg = get_external_asr_config(repo)
    return {
        "base_url": cfg["base_url"],
        "model": cfg["model"],
        "language": cfg["language"],
        "allow_public": cfg["allow_public"],
        "has_api_key": bool(cfg["api_key"]),
        "config_source": cfg["config_source"],
    }


@router.put("/v1/asr/external/settings")
async def update_external_asr_settings(body: ExternalAsrSettingsRequest, request: Request):
    from app.services.secret_store import encrypt_secret
    from engine.asr import get_asr_manager
    from engine.asr.external_http_engine import (
        EXTERNAL_ASR_SETTING_PREFIX,
        set_external_asr_settings_repo,
    )

    repo = getattr(request.app.state, "settings_repo", None)
    if repo is None:
        raise HTTPException(status_code=500, detail="settings repository unavailable")
    base_url = body.base_url.strip().rstrip("/")
    if base_url and not base_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=422, detail="外部 ASR 地址必须以 http:// 或 https:// 开头")

    set_external_asr_settings_repo(repo)
    repo.set(f"{EXTERNAL_ASR_SETTING_PREFIX}base_url", base_url)
    repo.set(f"{EXTERNAL_ASR_SETTING_PREFIX}model", body.model.strip() or "whisper-1")
    repo.set(f"{EXTERNAL_ASR_SETTING_PREFIX}language", body.language.strip())
    repo.set(
        f"{EXTERNAL_ASR_SETTING_PREFIX}allow_public",
        str(body.allow_public).lower(),
    )
    if body.clear_api_key:
        repo.delete(f"{EXTERNAL_ASR_SETTING_PREFIX}api_key")
    elif body.api_key and body.api_key.strip():
        repo.set(
            f"{EXTERNAL_ASR_SETTING_PREFIX}api_key",
            encrypt_secret(body.api_key.strip()),
        )

    # Clear cached external_openai instance so next use/switch picks up new settings;
    # if external_openai is currently active, reload it immediately.
    manager = get_asr_manager()
    cache = getattr(manager, "_engine_cache", None)
    if isinstance(cache, dict):
        cache.pop("external_openai", None)
    if manager.current_type == "external_openai" and base_url:
        result = await asyncio.to_thread(manager.switch_engine, "external_openai")
        if result.get("success"):
            runtime = getattr(request.app.state, "runtime", None)
            if runtime is not None:
                runtime.set_asr(manager.get_engine())

    return get_external_asr_settings(request)


class HotwordsUpdateRequest(BaseModel):
    """自定义热词与领域词表配置."""

    words: list[str] | str = Field(default_factory=list)
    include_people: bool = True


@router.get("/v1/asr/hotwords")
def get_hotwords_settings(request: Request):
    """获取热词词表配置及当前生效的完整词表（含自动联动人物姓名）."""
    from app.services.hotwords import get_hotwords_config, resolve_effective_hotwords

    settings_repo = request.app.state.settings_repo
    people_repo = getattr(request.app.state, "people_repo", None)
    cfg = get_hotwords_config(settings_repo)
    effective = resolve_effective_hotwords(settings_repo, people_repo)
    return {
        **cfg,
        "effective_words": effective,
    }


@router.put("/v1/asr/hotwords")
def update_hotwords_settings(body: HotwordsUpdateRequest, request: Request):
    """保存自定义热词与人物姓名自动联动开关."""
    from app.services.hotwords import resolve_effective_hotwords, save_hotwords_config

    settings_repo = request.app.state.settings_repo
    people_repo = getattr(request.app.state, "people_repo", None)
    cfg = save_hotwords_config(
        settings_repo,
        words=body.words,
        include_people=body.include_people,
    )
    return {
        **cfg,
        "effective_words": resolve_effective_hotwords(settings_repo, people_repo),
    }


class WebhookUpdateRequest(BaseModel):
    """Webhook 通知配置."""

    enabled: bool = False
    url: str = ""
    format: str = "generic"
    allow_public: bool = False
    events: list[str] = Field(default_factory=lambda: ["meeting.completed", "note.generated"])
    secret: Optional[str] = None
    clear_secret: bool = False


@router.get("/v1/settings/webhook")
def get_webhook_settings(request: Request):
    """获取 Webhook 通知配置（密钥脱敏）."""
    from app.services.webhook import get_webhook_config

    return get_webhook_config(request.app.state.settings_repo, mask_secret=True)


@router.put("/v1/settings/webhook")
def update_webhook_settings(body: WebhookUpdateRequest, request: Request):
    """保存 Webhook 通知配置."""
    from app.services.llm_gateway import EndpointSecurityError
    from app.services.webhook import save_webhook_config

    try:
        return save_webhook_config(
            request.app.state.settings_repo,
            enabled=body.enabled,
            url=body.url,
            fmt=body.format,
            allow_public=body.allow_public,
            events=body.events,
            secret=body.secret,
            clear_secret=body.clear_secret,
        )
    except (EndpointSecurityError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/v1/settings/webhook/test")
async def test_webhook_settings(request: Request):
    """发送一条测试事件到已保存的 Webhook 地址."""
    from app.services.llm_gateway import EndpointSecurityError
    from app.services.webhook import dispatch_webhook_event

    try:
        return await dispatch_webhook_event(
            request.app.state.settings_repo,
            "webhook.test",
            {"message": "Matrix Live Diarizer webhook test"},
            force=True,
        )
    except (EndpointSecurityError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Webhook 请求失败: {exc}") from exc
