"""告警外发：飞书群机器人 Webhook / SMTP 邮件。

原则：
- 渠道未配置就跳过（skipped），不算失败；
- 发送失败只返回原因字符串，绝不抛异常，不能影响指标采集器；
- 阻塞 IO（smtplib）放线程池执行。
"""

from __future__ import annotations

import asyncio
import smtplib
import ssl
from email.message import EmailMessage

import httpx

from agentpulse.core.config import Settings

_LEVEL_TEXT = {"critical": "严重", "warn": "警告"}


def _format_text(alert: dict) -> str:
    level = _LEVEL_TEXT.get(alert.get("level", ""), alert.get("level", ""))
    return (
        f"[AgentPulse 运维告警] {level}\n"
        f"指标：{alert.get('name', '')}（来源 {alert.get('source', '')}）\n"
        f"详情：{alert.get('message', '')}\n"
        f"时间：{alert.get('ts', '')}"
    )


async def _send_feishu(webhook: str, text: str) -> str:
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(
                webhook,
                json={"msg_type": "text", "content": {"text": text}},
            )
        if resp.status_code >= 400:
            return f"error: HTTP {resp.status_code}"
        data = resp.json() if resp.content else {}
        code = data.get("code", data.get("StatusCode", 0))
        if code not in (0, None):
            return f"error: code {code} {data.get('msg', '')}".strip()
        return "sent"
    except Exception as exc:  # noqa: BLE001
        return f"error: {type(exc).__name__}"


def _send_email(cfg: Settings, text: str) -> str:
    try:
        msg = EmailMessage()
        msg["Subject"] = "[AgentPulse] 运维告警"
        msg["From"] = cfg.smtp_from or cfg.smtp_user
        msg["To"] = cfg.alert_email_to
        msg.set_content(text)
        if cfg.smtp_ssl:
            with smtplib.SMTP_SSL(
                cfg.smtp_host, cfg.smtp_port, timeout=10,
                context=ssl.create_default_context(),
            ) as server:
                if cfg.smtp_user:
                    server.login(cfg.smtp_user, cfg.smtp_password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=10) as server:
                server.starttls(context=ssl.create_default_context())
                if cfg.smtp_user:
                    server.login(cfg.smtp_user, cfg.smtp_password)
                server.send_message(msg)
        return "sent"
    except Exception as exc:  # noqa: BLE001
        return f"error: {type(exc).__name__}"


async def notify_alert(alert: dict) -> dict[str, str]:
    """向已配置的渠道外发一条告警，返回各渠道结果。"""
    cfg = Settings()
    text = _format_text(alert)
    result: dict[str, str] = {}

    if cfg.alert_feishu_webhook:
        result["feishu"] = await _send_feishu(cfg.alert_feishu_webhook, text)
    else:
        result["feishu"] = "skipped"

    if cfg.alert_email_to and cfg.smtp_host:
        result["email"] = await asyncio.to_thread(_send_email, cfg, text)
    else:
        result["email"] = "skipped"

    return result
