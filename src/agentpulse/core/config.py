from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """运行时配置，全部来自环境变量或 .env。"""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # 模型槽位：与 RagAgent 同一套 CHAT_* 约定
    chat_model: str = "deepseek-v4-flash"
    chat_base_url: str = "https://api.deepseek.com/v1"
    chat_api_key: str = ""

    # 向量检索（混合检索）：模型名与端点为后端内置默认值，不暴露到前端设置页。
    # 仅当显式配置了后端 EMBEDDING_API_KEY 后才真正启用；未配置时纯 BM25，不打任何向量上游。
    embedding_model: str = "BAAI/bge-m3"
    embedding_base_url: str = "https://api.siliconflow.cn/v1"
    embedding_api_key: str = ""

    # 抓取
    per_source_limit: int = 20
    max_papers: int = 40
    default_days: int = 14
    # 填了邮箱会进入 OpenAlex / Crossref 的 polite pool，限流更宽松
    contact_email: str = ""

    # 并发与预算
    max_concurrency: int = 4
    token_budget: int = 120_000

    # 可选上游
    semantic_scholar_api_key: str = ""
    ncbi_api_key: str = ""

    # 网络
    request_timeout: float = 30.0
    llm_timeout: float = 120.0
    http_retries: int = 3

    # 持久化
    db_path: str = "data/agentpulse.db"
    max_history: int = 500

    # 鉴权
    auth_secret: str = ""
    token_expire_days: int = 7
    # 是否开放自助注册（默认关闭，公网部署时按需开启）
    allow_registration: bool = False

    # 告警外发：任一渠道未配置则跳过，面板内始终记录
    alert_feishu_webhook: str = ""
    alert_email_to: str = ""
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_ssl: bool = True

    # Prometheus /metrics 抓取令牌；留空表示允许匿名抓取
    metrics_token: str = ""

    @property
    def llm_enabled(self) -> bool:
        """没有 key 就直接走规则降级路径，不抛异常。"""
        return bool(self.chat_api_key and self.chat_base_url and self.chat_model)

    @property
    def effective_embedding_base_url(self) -> str:
        return self.embedding_base_url or self.chat_base_url

    @property
    def embedding_enabled(self) -> bool:
        """模型名与端点为后端默认值；只有显式配置了后端 EMBEDDING_API_KEY 才启用混合检索，
        未配置时纯 BM25、不打向量上游；向量调用失败也会自动降级为纯 BM25。"""
        return bool(self.embedding_model and self.embedding_api_key and self.effective_embedding_base_url)
