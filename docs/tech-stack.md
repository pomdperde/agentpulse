# AgentPulse 技术栈拆解

> 版本：0.2.0 · 更新日期：2026-11-18
> 定位：多 Agent 的 Agent 领域热点检索与论文汇总系统

---

## 一、项目概览

| 维度 | 选型 | 说明 |
|---|---|---|
| 语言 | Python 3.12+ | `requires-python = ">=3.12"`，使用 `from __future__ import annotations`、`str \| None` 等 3.10+ 语法 |
| 运行形态 | 单进程 FastAPI 服务 | `uvicorn` 启动，无消息队列、无外部缓存服务 |
| 架构分层 | 四层 | `core / infra / pipeline / api` |
| 部署依赖 | 仅 Python + pip | 零外部服务（DB 用 SQLite 文件，LLM 走 HTTP） |
| 代码行数 | ~6,000 行 | 全部自研，无重量级框架依赖 |

---

## 二、核心依赖（5 个第三方库）

项目刻意控制依赖面，`pyproject.toml` 只声明 5 个运行时依赖：

```toml
dependencies = [
    "httpx>=0.28.1",      # 异步 HTTP 客户端
    "pydantic>=2.7",      # 数据模型校验
    "pydantic-settings>=2.3",  # 环境变量配置加载
    "fastapi>=0.110",     # Web 框架
    "uvicorn>=0.29",      # ASGI 服务器
]
```

**没有使用的常见库**：无 SQLAlchemy / Alembic、无 Redis、无 Celery、无 JWT 第三方库（手写）、无前端构建工具。

---

## 三、分层技术栈

### 3.1 领域核心层 `core/`

| 文件 | 技术 | 职责 |
|---|---|---|
| `config.py` | pydantic-settings | 运行时配置，从 `.env` / 环境变量加载，含 `llm_enabled` 派生属性 |
| `models.py` | pydantic v2 `BaseModel` | 统一数据模型：`Paper` / `Plan` / `RunMeta` / `Analysis` / `Synthesis` / `Critique` / `Theme`，`SourceName` 用 `Literal` 约束 12 个源 |
| `settings_store.py` | json + pathlib | 可写配置的持久化（`data/settings.json`），支持优先级 `env > json > .env` |
| `taxonomy.py` | 纯 Python 数据结构 | 学科体系树（门类 → 一级 → 二级 → 三级），含热点预设 `TOPIC_PRESETS` |
| `venues.py` | 正则 + 纯 Python | 会议/期刊名称归一化与匹配 |

### 3.2 基础设施层 `infra/`

| 文件 | 技术 | 职责 |
|---|---|---|
| `db.py` | 标准库 `sqlite3` | SQLite 单文件持久化，WAL 模式 + 单连接 + 线程锁，IO 走 `asyncio.to_thread` 不阻塞事件循环 |
| `auth.py` | 标准库 `hashlib` + `hmac` + `base64` | JWT（手写 HS256）+ PBKDF2（sha256, 100k 轮）密码哈希，零第三方依赖 |
| `http.py` | `httpx.AsyncClient` | 异步 HTTP 客户端：连接池（`max_connections`）、keep-alive、对 429/5xx/超时重试、指数退避 |
| `sources.py` | 标准库 `xml.etree.ElementTree` + httpx | 12 个公开数据源的抓取与归一化，解析 Atom/XML/JSON 响应 |
| `metrics.py` | OpenAlex API + 本地 JSON | 期刊/会议影响力评分，OpenAlex `2yr_mean_citedness` 作为影响因子代理，进程内 6h 缓存 |
| `llm.py` | httpx + OpenAI 兼容协议 | LLM 客户端：聊天补全、成本记账（token 预算）、JSON 输出解析（兼容围栏/裸 JSON）、未配置时自动降级 |
| `trace.py` | 标准库 `json` + 文件 IO | 事件流 JSONL 落盘，实时 flush，崩溃不丢事件；listener 回调推送给 SSE |
| `providers/offline.py` | 纯 Python + 内置数据 | 离线演示语料（`data/fixtures.json`），无网络时可跑通全流程 |

### 3.3 应用编排层 `pipeline/`

| 文件 | 技术 | 职责 |
|---|---|---|
| `orchestrator.py` | asyncio + 协程编排 | `Pipeline` 类：7 步流水线串行推进，主题串行、阶段落盘、事件 trace、失败降级、并发控制 |
| `agents/base.py` | 纯 Python 基类 | `Agent` 基类：无状态，只持有 `llm / settings / trace` 依赖 |
| `agents/planner.py` | LLM + 规则降级 | 把主题拆成子主题与检索式 |
| `agents/curator.py` | 去重 + 打分排序 | 调用 `scoring.dedupe / rank`，结合影响因子截断 |
| `agents/analyst.py` | LLM + 规则降级 | 逐篇抽取问题、方法、贡献 |
| `agents/synthesizer.py` | LLM + 启发式聚类 | 聚类主题、归纳趋势；LLM 不可用时走 `heuristic_synthesis` |
| `agents/critic.py` | LLM + 规则评分 | 校验引用与覆盖率，评估报告质量，不通过可重试一次 |
| `scoring.py` | 纯 Python 算法 | BM25 文本打分 + 源权重 + 时间衰减，去重与排序 |
| `qa.py` | BM25 + 跨语言检索 | 论文问答：基于候选论文的问答，带引用溯源 |
| `render.py` | 字符串模板 | Markdown 报告渲染，无模板引擎 |
| `html_report.py` | 字符串拼接 | HTML 报告渲染，内联 CSS，独立可打开 |
| `cleanup.py` | `shutil` + pathlib | 报告轮转：保留 N 轮，跳过执行中任务 |

**7 步流水线**：`Planner → Search → Curator → Analyst → Synthesizer → Critic → Writer`

### 3.4 接口层 `api/`

| 文件 | 技术 | 职责 |
|---|---|---|
| `web.py` | FastAPI + `StreamingResponse` | 全部路由：任务 CRUD、SSE 事件流、鉴权、用户管理、配置、清理；静态文件挂载 |
| `cli.py` | 标准库 `argparse` | CLI 入口：`run / clean / serve` 三个子命令 |

---

## 四、Web 技术栈

### 后端

| 组件 | 技术 | 说明 |
|---|---|---|
| Web 框架 | FastAPI 0.110+ | 类型注解驱动，自动 OpenAPI 文档 |
| ASGI 服务器 | uvicorn 0.29+ | 单进程启动 |
| 实时推送 | Server-Sent Events (SSE) | `StreamingResponse(media_type="text/event-stream")`，`asyncio.Event` 信号唤醒，15s keepalive |
| 静态服务 | FastAPI `StaticFiles` | 挂载 `/assets` 指向 `web/` 目录 |
| 数据校验 | pydantic v2 | 请求体 `BaseModel`（`RunRequest` / `AskRequest` 等） |
| 依赖注入 | FastAPI `Depends` | `auth.get_current_user` / `require_admin` 路由守卫 |

### 前端

| 组件 | 技术 | 说明 |
|---|---|---|
| 框架 | 原生 HTML + CSS + 原生 JS | 无 React/Vue，无构建步骤，直接由 FastAPI 静态托管 |
| 状态管理 | `localStorage` | 存储 JWT token 与当前用户信息 |
| 实时通信 | `EventSource` API | 浏览器原生 SSE 客户端，接收进度推送 |
| 样式 | 手写 CSS | `web/styles.css`，深色模式用 `prefers-color-scheme` |
| DOM 操作 | 原生 `document.querySelector` | 无 jQuery，无虚拟 DOM |
| 配置面板 | 原生 JS 渲染 | `web/settings.js` |

---

## 五、数据持久化技术栈

### 5.1 SQLite 数据库

| 项 | 技术 |
|---|---|
| 引擎 | Python 标准库 `sqlite3`（无 ORM） |
| 模式 | WAL（Write-Ahead Logging），并发写安全 |
| 连接 | 进程内单连接 + `threading.Lock` |
| 异步化 | 全部 DB 操作用 `asyncio.to_thread` 包裹，不阻塞事件循环 |
| 文件位置 | `data/agentpulse.db`（已 gitignore） |
| 迁移 | 手写幂等 `_MIGRATIONS`（`ALTER TABLE ADD COLUMN`），无 Alembic |

**三张表**：
- `users` — 用户表（username / password_hash / salt / role / timestamps）
- `runs` — 任务历史（id / user_id / topic / status / params / 统计字段）
- `events` — 事件流（run_id / seq / payload JSON），带外键级联删除

### 5.2 文件系统落盘

| 产物 | 路径 | 格式 |
|---|---|---|
| 报告 Markdown | `reports/<run>/report.md` | 文本 |
| 报告 HTML | `reports/<run>/report.html` | 自包含 HTML（内联 CSS） |
| 事件流 | `reports/<run>/events.jsonl` | JSON Lines，实时 flush |
| 阶段产物 | `reports/<run>/plan.json` / `candidates.json` / `analyses.json` / `synthesis.json` / `critique.json` | JSON |
| 配置文件 | `data/settings.json` | JSON，可通过 API 读写 |
| 影响因子覆盖 | `data/journal_metrics.json` | JSON，用户自有数据优先级高于 OpenAlex |

---

## 六、鉴权与安全技术栈

| 能力 | 技术实现 | 说明 |
|---|---|---|
| 密码哈希 | 标准库 `hashlib.pbkdf2_hmac` | SHA-256，100,000 轮迭代，16 字节随机盐，`hmac.compare_digest` 防时序攻击 |
| Token | 手写 JWT（HS256） | 标准库 `hmac.new(sha256)` + `base64.urlsafe_b64encode`，无 `PyJWT` 依赖 |
| 传输 | HTTP Bearer | FastAPI `HTTPBearer`，`Authorization: Bearer <token>` |
| 角色 | admin / user | `require_admin` 依赖注入守卫用户管理接口 |
| 密钥 | `AUTH_SECRET` 环境变量 | 未配置时生成进程级随机密钥（重启后 token 失效，生产必须配置） |
| Token 过期 | 默认 7 天 | `token_expire_days` 可配置 |

---

## 七、外部数据源（12 个公开 API）

全部通过 `httpx` 异步并发抓取，`HttpClient` 统一管理连接池与重试：

| 数据源 | API 协议 | 用途 |
|---|---|---|
| arXiv | Atom XML（`export.arxiv.org/api/query`） | 预印本 |
| OpenReview | JSON REST | 会议论文 |
| OpenAlex | JSON REST | 论文 + 期刊影响力 |
| Crossref | JSON REST | DOI 元数据 |
| PubMed | NCBI E-utilities XML | 生物医学文献 |
| Europe PMC | JSON REST | 生命科学文献 |
| Semantic Scholar | JSON REST | 论文图谱（可选 API Key） |
| Hacker News | Algolia JSON API | 技术社区热点 |
| DOAJ | JSON REST | 开放获取期刊 |
| bioRxiv | JSON REST | 生物学预印本 |
| HAL | JSON REST | 法国开放仓储 |
| Zenodo | JSON REST | 开放研究数据 |

**并发策略**：每个源取少量查询（默认前 2 条），`max_concurrency` 控制并发数（默认 4），HTTP 连接池 `max_connections = max_concurrency * 4`。

---

## 八、LLM 集成技术栈

| 项 | 技术 |
|---|---|
| 协议 | OpenAI 兼容 Chat Completions API |
| 客户端 | `httpx.AsyncClient` 手写，无 `openai` SDK |
| 默认模型 | `deepseek-v4-flash`（`https://api.deepseek.com/v1`） |
| 输出解析 | 兼容裸 JSON / ` ```json ` 围栏 / 首尾截取三种形态 |
| 成本控制 | `token_budget`（默认 120k），超限抛 `BudgetExceeded` |
| 降级策略 | 未配置 API Key 时自动走规则模式（`llm_enabled` 为 False） |
| 重试 | LLM 超时与 5xx 重试，4xx 直接失败 |
| 质量混合 | Critic 评分 = 模型评分 60% + 规则评分 40% |

---

## 九、配置管理技术栈

| 项 | 技术 | 说明 |
|---|---|---|
| 配置类 | `pydantic-settings` `BaseSettings` | 类型安全，支持 `.env` 文件 |
| 优先级 | `env > data/settings.json > .env` | 环境变量覆盖最高 |
| 可写配置 | `settings_store.py` | 通过 API 修改后写回 `data/settings.json` |
| 示例 | `.env.example` | 列出所有可配置项，不含真实密钥 |

---

## 十、测试技术栈

| 项 | 技术 | 说明 |
|---|---|---|
| 测试框架 | 标准库 `unittest` | 无 pytest 依赖，`python -m unittest` 运行 |
| 路径处理 | `sys.path.insert` 注入 `src/` | 不依赖安装即可导入 |
| Mock | `unittest.mock.patch` | 替换 LLM / HTTP 等外部依赖 |
| 临时文件 | `tempfile` | 测试 DB 与报告用临时目录，不污染环境 |
| 覆盖范围 | core / infra / pipeline | 模型校验、鉴权、DB、metrics、清理、QA、各 Agent 规则降级路径 |

---

## 十一、构建与打包

| 项 | 技术 | 说明 |
|---|---|---|
| 构建后端 | hatchling | `pyproject.toml` 声明 `[build-system]` |
| 包发现 | `packages = ["src/agentpulse"]` | src-layout 布局 |
| 入口点 | `[project.scripts]` | `agentpulse = "agentpulse.cli:main"`，安装后可直接 `agentpulse serve` |
| 依赖管理 | 无 lock 文件 | 直接 `pip install -e .` 或 `pip install -r requirements.txt` |

---

## 十二、标准库自研组件清单

项目大量使用 Python 标准库替代第三方方案，降低依赖风险：

| 功能 | 标准库模块 | 替代的常见第三方库 |
|---|---|---|
| JWT 签发/校验 | `hmac` + `base64` + `json` | PyJWT |
| 密码哈希 | `hashlib.pbkdf2_hmac` | passlib / bcrypt |
| 数据库 | `sqlite3` | SQLAlchemy + 数据库驱动 |
| XML 解析 | `xml.etree.ElementTree` | lxml |
| CLI | `argparse` | click / typer |
| 测试 | `unittest` + `unittest.mock` | pytest |
| 并发 | `asyncio` + `asyncio.to_thread` | 线程池 / 队列框架 |
| 正则 | `re` | （文本打分与归一化） |
| 日期时间 | `datetime` + `date` | python-dateutil |
| 路径操作 | `pathlib` | os.path |
| JSON | `json` | （事件流与配置） |
| HTML 转义 | `html` | （数据源清洗） |

---

## 十三、技术栈全景图

```
┌─────────────────────────────────────────────────────────────────┐
│                        前端（web/）                              │
│   原生 HTML · 原生 CSS · 原生 JS · EventSource(SSE) · localStorage │
└───────────────────────────┬─────────────────────────────────────┘
                            │ HTTP + SSE
┌───────────────────────────▼─────────────────────────────────────┐
│                    接口层 api/web.py                             │
│   FastAPI · uvicorn · StreamingResponse · Depends · StaticFiles  │
│   路由守卫：JWT Bearer (auth.get_current_user / require_admin)    │
└───────┬───────────────────────┬───────────────────────┬─────────┘
        │                       │                       │
   任务调用                  事件推送                 用户/配置
        │                       │                       │
┌───────▼───────────────────────▼───────────────────────▼─────────┐
│                 应用编排层 pipeline/                             │
│   编排器 Pipeline · 7 Agent 流水线 · asyncio 协程                │
│   Planner → Search → Curator → Analyst → Synthesizer → Critic → Writer │
│   辅助：scoring · qa · render · html_report · cleanup            │
└───────┬───────────────────────┬───────────────────────┬─────────┘
        │ 调用                   │ 调用                   │ 调用
┌───────▼───────────────────────▼───────────────────────▼─────────┐
│                  基础设施层 infra/                               │
│   db(SQLite) · auth(JWT+PBKDF2) · http(httpx) · sources(12源)   │
│   metrics · llm(OpenAI兼容) · trace(JSONL) · providers/offline  │
└───────┬───────────────────────┬───────────────────────┬─────────┘
        │ 依赖                   │ 依赖                   │ 依赖
┌───────▼───────────────────────▼───────────────────────▼─────────┐
│                   领域核心层 core/                               │
│   config(pydantic-settings) · models(pydantic v2)               │
│   settings_store · taxonomy · venues                            │
└─────────────────────────────────────────────────────────────────┘
```

---

## 十四、关键设计决策

1. **单进程无外部服务**：SQLite 替代 MySQL/PostgreSQL，文件系统替代对象存储，降低部署门槛。
2. **标准库优先**：JWT、密码哈希、DB、CLI、测试全部用标准库，5 个第三方依赖即可运行。
3. **LLM 可选降级**：未配置 API Key 时全流程可跑（规则模式），保证离线可用。
4. **事件溯源式 trace**：每个阶段事件落盘 JSONL + 同步推 SSE，崩溃可恢复、可回放。
5. **异步不阻塞**：DB 与文件落盘走 `asyncio.to_thread`，网络走 httpx 异步，SSE 推送流畅。
6. **src-layout + 四层分层**：依赖方向 `api → pipeline → infra → core`，无反向依赖。
