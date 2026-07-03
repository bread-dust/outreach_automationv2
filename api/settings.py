"""FastAPI router for application settings management."""

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from core.config import (
    get_ai_base_url,
    get_ai_key,
    get_ai_model,
    get_ai_provider,
    get_setting,
    save_settings,
)

router = APIRouter()

# Provider presets: default base_url and placeholder model per provider
_PROVIDER_DEFAULTS = {
    "openai": {
        "base_url": "http://8.135.23.5:8080",
        "model": "gpt-5.4",
        "models": ["gpt-5.4", "gpt-4.1", "gpt-4.1-mini", "gpt-4o", "gpt-4o-mini", "o4-mini", "o3"],
    },
    "claude": {
        "base_url": "https://api.anthropic.com",
        "model": "claude-sonnet-4-20250514",
        "models": ["claude-opus-4-20250514", "claude-sonnet-4-20250514",
                    "claude-sonnet-4-5-20241022", "claude-haiku-4-5-20241022"],
    },
    "gemini": {
        "base_url": "https://generativelanguage.googleapis.com",
        "model": "gemini-2.5-flash",
        "models": ["gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.0-flash"],
    },
}


class SettingsUpdateBody(BaseModel):
    ai_provider: str | None = None
    ai_base_url: str | None = None
    ai_key: str | None = None
    ai_model: str | None = None


@router.get("/")
def get_settings():
    """Return current settings (mask the API key for display)."""
    key = get_ai_key()
    masked = ""
    if key:
        masked = key[:4] + "****" + key[-4:] if len(key) > 8 else "****"
    return {
        "ai_provider": get_ai_provider(),
        "ai_base_url": get_ai_base_url(),
        "ai_key_masked": masked,
        "ai_key_set": bool(key),
        "ai_model": get_ai_model(),
        "provider_defaults": _PROVIDER_DEFAULTS,
        # Legacy field names for backward compat with any external consumers
        "sub2api_key_masked": masked,
        "sub2api_key_set": bool(key),
        "sub2api_base": get_ai_base_url(),
    }


@router.post("/")
def update_settings(body: SettingsUpdateBody):
    """Save settings to disk."""
    updates = {}
    if body.ai_provider is not None:
        provider = body.ai_provider.strip().lower()
        if provider not in _PROVIDER_DEFAULTS:
            raise HTTPException(status_code=400,
                                detail=f"不支持的 provider: {provider}，"
                                       f"支持: {', '.join(_PROVIDER_DEFAULTS)}")
        updates["ai_provider"] = provider
    if body.ai_base_url is not None:
        updates["ai_base_url"] = body.ai_base_url.strip()
    if body.ai_key is not None:
        updates["ai_key"] = body.ai_key.strip()
        # Also update legacy key for backward compat
        updates["sub2api_key"] = body.ai_key.strip()
    if body.ai_model is not None:
        updates["ai_model"] = body.ai_model.strip()
    if not updates:
        raise HTTPException(status_code=400, detail="没有要更新的设置")
    save_settings(updates)
    return {"message": "设置已保存"}


@router.post("/test-ai")
def test_ai_connection():
    """Send a minimal chat completion request to verify connectivity."""
    from core.ai_client import chat_completion

    key = get_ai_key()
    if not key:
        return {"ok": False, "message": "未配置 API Key"}

    provider = get_ai_provider()
    model = get_ai_model()

    try:
        reply = chat_completion(
            messages=[{"role": "user", "content": "Reply with exactly: OK"}],
            max_tokens=256,
            timeout=30,
            max_retries=2,
        )
        return {
            "ok": True,
            "message": f"连接成功 — Provider: {provider}, 模型: {model}, 回复: {reply[:100]}",
        }
    except Exception as exc:
        return {"ok": False, "message": f"连接失败: {exc}"}
