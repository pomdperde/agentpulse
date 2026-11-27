"""用户级模型与数据源配置：读取、保存、按用户生成生效 Settings。

策略：
- 模型 Key / 接口地址 / 模型名完全按用户隔离，未配置则走规则模式
- NCBI Key 同样按用户隔离，未配置则不带 Key 请求
- 联系邮箱未配置时沿用全局值（非敏感，仅用于礼貌池）
- API Key 使用 secret_box 加密后落库，接口只返回掩码
"""

from __future__ import annotations

from typing import Any

from agentpulse.core import settings_store
from agentpulse.core.config import Settings
from agentpulse.infra import db, secret_box


async def describe(user_id: int) -> dict[str, Any]:
    """返回给前端的配置视图，密钥只给掩码。"""
    row = await db.get_user_settings(user_id)
    base = Settings()
    chat_key = secret_box.decrypt(row["chat_api_key_enc"]) if row else ""
    ncbi_key = secret_box.decrypt(row["ncbi_api_key_enc"]) if row else ""
    return {
        "chat": {
            "configured": bool(chat_key),
            "key_hint": secret_box.mask(chat_key),
            "base_url": (row["chat_base_url"] if row else "") or "",
            "model": (row["chat_model"] if row else "") or "",
            "default_base_url": base.chat_base_url,
            "default_model": base.chat_model,
        },
        "ncbi": {
            "configured": bool(ncbi_key),
            "key_hint": secret_box.mask(ncbi_key),
        },
        "contact_email": (row["contact_email"] if row else "") or "",
        "llm_ready": bool(chat_key),
    }


async def effective_for_user(user_id: int | None) -> Settings:
    """生成该用户执行任务时使用的配置；无用户时等于规则模式。"""
    base = settings_store.effective_settings()
    updates: dict[str, Any] = {"chat_api_key": "", "ncbi_api_key": ""}
    if user_id is None:
        return base.model_copy(update=updates)

    row = await db.get_user_settings(user_id)
    if row is not None:
        chat_key = secret_box.decrypt(row["chat_api_key_enc"])
        if chat_key:
            updates["chat_api_key"] = chat_key
        if row["chat_base_url"]:
            updates["chat_base_url"] = row["chat_base_url"]
        if row["chat_model"]:
            updates["chat_model"] = row["chat_model"]
        ncbi_key = secret_box.decrypt(row["ncbi_api_key_enc"])
        if ncbi_key:
            updates["ncbi_api_key"] = ncbi_key
        if row["contact_email"]:
            updates["contact_email"] = row["contact_email"]
    return base.model_copy(update=updates)


async def save(
    user_id: int,
    *,
    chat_api_key: str | None = None,
    chat_base_url: str | None = None,
    chat_model: str | None = None,
    ncbi_api_key: str | None = None,
    contact_email: str | None = None,
) -> dict[str, Any]:
    """保存配置；字段为 None 表示不改，空字符串表示清除。"""
    fields: dict[str, Any] = {}
    if chat_api_key is not None:
        fields["chat_api_key_enc"] = secret_box.encrypt(chat_api_key)
    if chat_base_url is not None:
        fields["chat_base_url"] = chat_base_url
    if chat_model is not None:
        fields["chat_model"] = chat_model
    if ncbi_api_key is not None:
        fields["ncbi_api_key_enc"] = secret_box.encrypt(ncbi_api_key)
    if contact_email is not None:
        fields["contact_email"] = contact_email
    if fields:
        await db.upsert_user_settings(user_id, **fields)
    return await describe(user_id)
