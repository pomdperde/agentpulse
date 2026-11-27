"""用户级密钥加密：Fernet（AES-128-CBC + HMAC），根密钥由 AUTH_SECRET 派生。

设计：
- 使用 HKDF-SHA256 从 AUTH_SECRET 派生 32 字节密钥，再交给 Fernet
- 仅加密 API Key 类字段；接口地址、模型名、邮箱等非敏感字段明文存储
- AUTH_SECRET 变更后旧密文无法解密，读取时按「未配置」处理
"""

from __future__ import annotations

import base64

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from agentpulse.infra.auth import get_secret

_SALT = b"agentpulse-user-secret-v1"
_INFO = b"fernet-key"


def _fernet() -> Fernet:
    derived = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_SALT,
        info=_INFO,
    ).derive(get_secret().encode("utf-8"))
    return Fernet(base64.urlsafe_b64encode(derived))


def encrypt(value: str) -> str:
    """加密明文；空字符串返回空字符串。"""
    if not value:
        return ""
    return _fernet().encrypt(value.encode("utf-8")).decode("ascii")


def decrypt(token: str) -> str:
    """解密；空值或解密失败返回空字符串。"""
    if not token:
        return ""
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        return ""


def mask(value: str) -> str:
    """返回掩码提示，例如 ****abcd。"""
    if not value:
        return ""
    if len(value) <= 4:
        return "****"
    return "****" + value[-4:]
