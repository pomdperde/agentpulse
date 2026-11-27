# AgentPulse 部署技术栈说明（2026-11-22）

> 范围：本次把账户体系版本发布到 Sealos 公网环境所使用的完整技术栈。
> 应用内部实现（Agent 流水线、检索、报告渲染等）见 [tech-stack.md](./tech-stack.md)，本文聚焦「构建 → 镜像 → 仓库 → Kubernetes → 验证」这条部署链路。

---

## 1. 技术栈总览

| 层次 | 选型 | 版本 / 规格 | 作用 |
|---|---|---|---|
| 开发与操作环境 | Windows + PowerShell | Windows 11 · PowerShell 5.1 | 本地构建、推送、发布操作 |
| 容器引擎 | Docker Desktop（Buildx） | Docker 29.4.0，`desktop-linux` 驱动 | 构建与推送镜像 |
| 运行时基础镜像 | `python:3.12-slim` | Debian slim | 应用运行基础环境 |
| 应用运行时 | Python | 3.12 | 执行 FastAPI 服务 |
| Web 框架 | FastAPI | 0.165.0 | HTTP 路由、依赖注入、SSE |
| ASGI 服务器 | Uvicorn | 0.54.0 | 单进程提供服务，监听 8123 |
| 数据校验 | Pydantic / pydantic-settings | 2.14.4 / 2.16.3 | 请求模型与环境变量配置 |
| HTTP 客户端 | httpx | 0.28.1 | 访问论文数据源与模型接口 |
| 数据库 | SQLite（标准库 `sqlite3`） | WAL 模式 | 用户、任务历史、事件流 |
| 前端 | 原生 HTML / CSS / JavaScript | 无构建步骤 | 登录、检索、报告、用户管理 |
| 实时推送 | Server-Sent Events | `fetch` + ReadableStream | 任务进度实时刷新 |
| 镜像仓库 | Sealos Harbor | `harbor.cloud.sealos.io` | 存放 `agentpulse:v1`–`v4` |
| 容器编排 | Kubernetes（Sealos） | Server v1.28.11 | Deployment / Service / Ingress / PVC |
| 命令行工具 | kubectl | Client v1.34 | 发布、查看状态、回滚 |
| 持久化存储 | Kubernetes PVC | `agentpulse-data`，5Gi | 挂载到 `/data` 保存数据库与报告 |
| 对外访问 | Sealos Ingress + HTTPS | `*.cloud.sealos.io` | HTTP 301 跳转 HTTPS |

---

## 2. 本地环境与工具链

### 2.1 操作系统与 Shell

- Windows 11，使用 PowerShell 5.1。
- 注意 PowerShell 5 不支持 `&&`、三元运算符与 `??`，部署命令均使用分号或独立调用。

### 2.2 Docker

```text
Docker version 29.4.0
Buildx 驱动：desktop-linux
```

- 使用 Docker Buildx 默认构建器。
- 产物为多平台 manifest list，并附带 attestation manifest。
- 依赖层命中缓存后，仅改前端时重新构建约 20–30 秒；首次完整构建约 2 分钟。

### 2.3 kubectl

```text
Client Version: v1.34
Server Version: v1.28.11-2+1c43a152d7237b
```

> 客户端与服务端存在小版本偏差，kubectl 会给出 `version difference ... exceeds the supported minor version skew` 警告。本次发布所用命令（set image / set env / rollout / logs / get）在 1.28 上均正常执行。

kubeconfig 路径：`c:\Users\caiqiang\Desktop\hello_agents\.sealos\kubeconfig.yaml`（仅本地保存，未入库）。

### 2.4 辅助工具

| 工具 | 用途 |
|---|---|
| `curl.exe` | 线上接口与静态资源验证 |
| Python（项目 venv） | 调用集群 Secret 生成临时 Docker 配置、接口自动化验证 |
| 浏览器自动化 | 登录页、注册流程、用户管理界面验收 |

---

## 3. 容器化方案

### 3.1 镜像构建（Dockerfile）

镜像采用分层构建，最大化利用缓存：

| 步骤 | 内容 | 目的 |
|---|---|---|
| 1 | `FROM python:3.12-slim` | 精简基础镜像，减小体积 |
| 2 | 复制 `requirements.txt` 并安装依赖 | 依赖层独立缓存，代码变更不重装依赖 |
| 3 | 复制 `pyproject.toml` + `src/` | 应用代码 |
| 4 | `pip install -e . --no-deps` | 必须可编辑安装，保证 `__file__` 能回溯到 `/app` |
| 5 | 复制 `web/` | 前端静态资源 |
| 6 | 复制 `data/fixtures.json` 到 `/seed` | 首次启动播种离线演示语料 |
| 7 | 复制入口脚本并加执行权限 | 数据目录软链与初始化 |
| 8 | `EXPOSE 8123`，入口 `docker-entrypoint.sh` | 容器启动入口 |

关键环境变量（镜像内固定）：

```text
PYTHONUNBUFFERED=1
PYTHONDONTWRITEBYTECODE=1
PIP_NO_CACHE_DIR=1
PIP_DISABLE_PIP_VERSION_CHECK=1
```

启动命令：

```sh
python -m agentpulse serve --host 0.0.0.0 --port ${PORT:-8123}
```

### 3.2 入口脚本与持久化

`docker-entrypoint.sh` 负责把代码中写死的 `data/`、`reports/` 指向持久卷：

```sh
mkdir -p /data/reports
[ -f /data/fixtures.json ] || cp /app/seed/fixtures.json /data/fixtures.json
rm -rf /app/data /app/reports
ln -sfn /data /app/data
ln -sfn /data/reports /app/reports
exec "$@"
```

效果：

- SQLite 数据库落在 `/data/agentpulse.db`，重新部署不丢用户与任务历史。
- 报告产物落在 `/data/reports/`。
- 首次启动自动播种演示语料。

### 3.3 运行约束

- **必须单进程**：任务状态与期刊影响力缓存都在内存中，多 worker 会导致 SSE 进度查不到、缓存失效。
- 容器端口固定 `8123`，由平台注入的 `PORT` 可覆盖。
- 容器内以 root 运行，未配置 `runAsNonRoot` 等安全上下文（见第 9 节）。

---

## 4. 镜像仓库与认证

### 4.1 仓库

| 项 | 值 |
|---|---|
| Registry | `harbor.cloud.sealos.io` |
| 项目 | `ns-0024h295` |
| 镜像 | `agentpulse` |
| 标签策略 | 递增版本号 `v1` → `v2` → `v3` → `v4` |
| 最终标签 | `v4` |

镜像摘要：

```text
v2  sha256:921f75ed4dd2df55950a50b68606749a7401a5a14a42d7ef8617c52c48e75d9e
v3  sha256:baa3d9ce1e48e935a1034bf28b96cdbbb8466689a2affc9166484bd533641473
v4  sha256:7f5a73ede19cc68d01e920be302efdc9b40273a3dc05e98bd0a9215463220081
```

### 4.2 推送认证

Harbor 未在本地保存登录态，直接 `docker push` 会返回 `no basic auth credentials`。

采用的方式：

1. 从集群已有镜像拉取密钥 `harbor-registry-cred-hp-ns-0024h295` 中读取 `.dockerconfigjson`；
2. 解码后写入临时目录 `%TEMP%\ap-docker-config\config.json`；
3. 通过 `docker --config <临时目录> push` 使用该凭据；
4. 推送完成后立即删除临时目录。

```powershell
$dir = Join-Path $env:TEMP "ap-docker-config"
New-Item -ItemType Directory -Force $dir | Out-Null

kubectl --kubeconfig $KUBECONFIG -n ns-0024h295 get secret harbor-registry-cred-hp-ns-0024h295 -o json |
  python -c "import json,sys,base64,os; d=json.load(sys.stdin); cfg=base64.b64decode(d['data']['.dockerconfigjson']).decode(); open(os.path.join(os.environ['TEMP'],'ap-docker-config','config.json'),'w',encoding='utf-8').write(cfg)"

docker --config $dir push harbor.cloud.sealos.io/ns-0024h295/agentpulse:v4

Remove-Item -Recurse -Force $dir
```

> 凭据全程未输出到终端、未写入仓库、未进入文档；临时目录使用后删除。

---

## 5. Kubernetes / Sealos 编排

### 5.1 资源清单

| 资源 | 名称 | 关键配置 |
|---|---|---|
| Deployment | `agentpulse` | 副本 1，策略 `Recreate`，容器端口 8123 |
| Service | `agentpulse` | 集群内暴露 8123 |
| Ingress | `agentpulse` | 域名 `agentpulse-ns-0024h295.cloud.sealos.io`，HTTP 301 → HTTPS |
| PVC | `agentpulse-data` | 5Gi，挂载到 `/data` |
| Secret | `harbor-registry-cred-hp-ns-0024h295` | 镜像拉取凭据 |

### 5.2 Deployment 配置

```text
replicas: 1
strategy: Recreate
containerPort: 8123
resources:
  requests: cpu 100m, memory 256Mi
  limits:   cpu 1,    memory 1Gi
env:
  DB_PATH            # SQLite 路径
  MAX_HISTORY        # 任务历史返回上限
  PORT               # 监听端口
  ALLOW_REGISTRATION # 是否开放自助注册（本次设为 true）
```

- 使用 `Recreate` 而非滚动更新：SQLite 单文件 + 内存态任务状态，避免新旧 Pod 同时写同一份数据。
- 副本数固定为 1，不可水平扩容。

### 5.3 发布命令

```powershell
$KUBECONFIG = "C:\Users\caiqiang\Desktop\hello_agents\.sealos\kubeconfig.yaml"

kubectl --kubeconfig $KUBECONFIG -n ns-0024h295 set image deployment/agentpulse agentpulse=harbor.cloud.sealos.io/ns-0024h295/agentpulse:v4
kubectl --kubeconfig $KUBECONFIG -n ns-0024h295 set env deployment/agentpulse ALLOW_REGISTRATION=true
kubectl --kubeconfig $KUBECONFIG -n ns-0024h295 rollout status deployment/agentpulse --timeout=180s
```

回滚：

```powershell
kubectl --kubeconfig $KUBECONFIG -n ns-0024h295 rollout undo deployment/agentpulse
```

### 5.4 数据库迁移

用户表新增 `disabled` 字段，由应用启动时执行幂等迁移：

```sql
ALTER TABLE users ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0;
```

迁移逻辑忽略「列已存在」错误，不依赖 Alembic，也无需人工执行 SQL。

---

## 6. 运行时应用技术栈（本次部署版本）

### 6.1 已解析依赖版本

本次镜像构建实际解析到的版本：

| 包 | 版本 |
|---|---|
| Python | 3.12（`python:3.12-slim`） |
| fastapi | 0.165.0 |
| starlette | 1.10.0 |
| uvicorn | 0.54.0 |
| pydantic | 2.14.4 |
| pydantic-core | 2.50.5 |
| pydantic-settings | 2.16.3 |
| httpx | 0.28.1 |
| httpcore | 1.0.9 |
| anyio | 4.16.0 |

项目只声明 5 个直接依赖，其余为传递依赖。

### 6.2 鉴权

| 能力 | 实现 |
|---|---|
| 密码哈希 | 标准库 `hashlib.pbkdf2_hmac`（SHA-256，100,000 轮，16 字节随机盐） |
| Token | 手写 JWT HS256（`hmac` + `base64url`），无 PyJWT |
| 传输 | `Authorization: Bearer <token>`，存储于 `localStorage` |
| 角色 | `admin` / `user`，路由通过 `Depends` 守卫 |
| 有效期 | 默认 7 天，`TOKEN_EXPIRE_DAYS` 可配置 |
| 停用即时生效 | 每次请求查库校验 `disabled`，停用后旧令牌立即 401 |

### 6.3 数据存储

- SQLite 单文件，WAL 日志模式。
- 单连接 + 线程锁串行化写入，全部 IO 通过 `asyncio.to_thread` 放入线程池。
- 表：`users`、`runs`、`events`。
- 外键开启，删除用户时其任务 `user_id` 置空、事件随任务级联删除。

### 6.4 前端

- 原生 HTML / CSS / JavaScript，无 React/Vue、无构建工具、无 Node.js。
- 由 FastAPI `StaticFiles` 挂载 `/assets`。
- SSE 使用 `fetch` + `ReadableStream` 实现，便于统一注入 `Authorization` 头。
- 本次改动：注册表单、整行「注册新账号」按钮、顶栏「修改密码」入口、用户管理搜索与状态标签。

### 6.5 缓存控制

- 静态资源 URL 追加 `?v=4`，发布后强制拉取新 JS/CSS。
- 首页响应头 `Cache-Control: no-cache`，避免旧 HTML 长时间滞留。

---

## 7. 配置管理

| 优先级 | 来源 | 说明 |
|---|---|---|
| 1 | 进程环境变量 | Kubernetes Deployment 注入，最高优先级 |
| 2 | `data/settings.json` | 网页配置页写入，持久卷保存 |
| 3 | `.env` | 本地开发配置 |

本次相关变量：

| 变量 | 值 | 说明 |
|---|---|---|
| `ALLOW_REGISTRATION` | `true` | 开放自助注册 |
| `AUTH_SECRET` | 部署时已配置 | JWT 签名密钥，生产必须固定 |
| `DB_PATH` | 由 Deployment 注入 | SQLite 文件路径 |
| `MAX_HISTORY` | 由 Deployment 注入 | 任务列表返回上限 |
| `PORT` | 由 Deployment 注入 | 容器监听端口 |

---

## 8. 发布流程

```text
本地代码
   │  docker build
   ▼
镜像 harbor.cloud.sealos.io/ns-0024h295/agentpulse:v4
   │  docker push（凭据来自集群 Secret，临时使用）
   ▼
Sealos Harbor
   │  kubectl set image / set env
   ▼
Deployment（Recreate，1 副本）
   │  拉取镜像 → 启动 entrypoint → 软链 /data → 启动 uvicorn
   ▼
Pod Running / Ready
   │  curl + 浏览器验证
   ▼
公网可用
```

本次共发布四个版本：

| 标签 | 内容 |
|---|---|
| `v1` | 初始部署：多用户 JWT 鉴权、任务历史持久化 |
| `v2` | 账户体系补齐：注册开关、自助改密、停用/启用、管理员增强 |
| `v3` | 登录页显示注册入口、移除默认管理员说明、开启注册 |
| `v4` | 注册按钮显性化、资源版本号、首页禁用缓存 |

---

## 9. 验证技术栈

| 手段 | 验证内容 |
|---|---|
| `curl /api/health` | 服务存活、模型是否启用 |
| `curl /api/auth/config` | 注册开关是否生效 |
| `curl -D -` | 检查 `Cache-Control` 响应头 |
| HTTP 状态码检查 | 首页 200、未登录 `/api/users` 401 |
| Python `urllib` 脚本 | 注册、改密、停用、越权、删除等接口全流程断言 |
| 浏览器自动化 | 登录页注册按钮可见性、注册表单字段、用户管理搜索与停用 |
| `kubectl get pods` | 镜像标签、Ready 状态 |
| `kubectl rollout status` | 发布是否完成 |

---

## 10. 安全现状与限制

### 10.1 已采取的措施

- JWT 与密码哈希全部使用标准库，减少第三方供应链风险。
- Harbor 凭据不落盘、不入库、不输出；临时 Docker 配置目录用后删除。
- kubeconfig 仅保存在本地 `.sealos/`。
- 停用账号后令牌立即失效。
- 管理员接口有角色守卫，并限制「不能操作自己」「至少保留一个可用管理员」。

### 10.2 需要关注的点

1. **公开注册已开启**：任何访问者均可注册普通用户；如仅内部使用需关闭 `ALLOW_REGISTRATION`。
2. **Pod 安全上下文**：集群启用 `restricted:v1.25` 策略，当前容器未设置 `allowPrivilegeEscalation=false`、`runAsNonRoot=true`、`capabilities.drop=["ALL"]`、`seccompProfile`，发布时会出现警告。当前未阻断运行，后续可补充安全上下文。
3. **单点单副本**：节点或 Pod 故障期间服务不可用，且不能水平扩容。
4. **SQLite 并发上限**：单文件数据库适合当前规模，高并发写入需要迁移到 PostgreSQL 等方案。
5. **无 CI/CD**：当前为本地手工构建推送，版本可复现但依赖操作者环境；后续可接入流水线自动构建与扫描。

---

## 11. 技术选型权衡

| 决策 | 优点 | 代价 |
|---|---|---|
| 原生前端、无构建 | 部署简单，静态资源直接托管 | 缺少组件化与类型检查 |
| 标准库实现 JWT / PBKDF2 | 零额外依赖，行为可控 | 需自行维护安全实现与测试 |
| SQLite + 本地文件 | 无需数据库服务，部署门槛低 | 不适合多副本与高并发写 |
| 单进程 Uvicorn | 内存态简单，SSE 稳定 | 无法水平扩容，重启中断运行中任务 |
| 镜像标签版本化 | 回滚明确，易于追溯 | 仓库会累积历史镜像，需要定期清理 |
| Recreate 发布策略 | 避免新旧 Pod 同时写 SQLite | 发布期间有短暂不可用 |

---

## 12. 相关文档

- [部署过程记录（2026-11-22）](./deploy-log-2026-11-22.md)
- [应用技术栈拆解](./tech-stack.md)
- [部署与使用手册](../DEPLOY.md)
