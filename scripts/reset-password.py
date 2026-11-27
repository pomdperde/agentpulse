"""运维用密码重置脚本：无需登录即可重置指定用户密码。

用法（在部署 Pod 上执行，程序从 stdin 读入，参数跟在后面）：

    Get-Content scripts/reset-password.py | kubectl --kubeconfig <kubeconfig> `
        -n ns-8eh5ejlm exec -i <pod> -- python - <用户名> <新密码>

重置后该用户所有已登录会话立即失效（JWT 密码指纹校验），需用新密码重新登录。
"""

import asyncio
import sys
from pathlib import Path

from agentpulse.core import settings_store
from agentpulse.infra import auth, db


async def main(username: str, new_password: str) -> int:
    if len(new_password) < 6:
        print("新密码至少 6 位")
        return 1
    settings = settings_store.effective_settings()
    # 容器 WORKDIR 为 /app，db_path 默认为 data/agentpulse.db
    db.init_db(Path.cwd() / settings.db_path)
    try:
        user = await db.get_user_by_username(username)
        if user is None:
            print(f"用户不存在：{username}")
            return 1
        pw_hash, salt = auth.hash_password(new_password)
        await db.update_user(user["id"], password_hash=pw_hash, salt=salt)
        print(f"已重置 {username} 的密码，该用户所有旧会话已失效")
        return 0
    finally:
        db.close_db()


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print("用法：python - <用户名> <新密码>（程序从 stdin 读入）")
        sys.exit(2)
    sys.exit(asyncio.run(main(sys.argv[1], sys.argv[2])))
