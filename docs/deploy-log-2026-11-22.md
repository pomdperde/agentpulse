# AgentPulse 部署记录：账户体系补齐与公网发布

- 日期：2026-11-22
- 环境：Sealos 命名空间 `ns-0024h295`
- 公网地址：https://agentpulse-ns-0024h295.cloud.sealos.io
- 最终镜像：`harbor.cloud.sealos.io/ns-0024h295/agentpulse:v4`
- 结果：账户注册 / 改密 / 停用启用功能已上线，注册入口可用，线上验证通过

---

## 1. 本次目标

1. 补充账户创建与管理能力：自助注册、自助改密、停用/启用账号、管理员用户管理增强。
2. 将新版本发布到 Sealos 公网环境。
3. 登录页提供清晰的「注册新账号」入口，并移除默认管理员账号说明。

---

## 2. 线上环境信息

| 项目 | 值 |
|---|---|
| 命名空间 | `ns-0024h295` |
| Deployment / Service / Ingress | `agentpulse` |
| 副本数 | 1（必须单进程，内存态任务状态不允许水平扩容） |
| 镜像仓库 | `harbor.cloud.sealos.io/ns-0024h295/agentpulse` |
| 最终镜像标签 | `v4` |
| 持久卷 | PVC `agentpulse-data`，5Gi，挂载到 `/data` |
| 数据库 | SQLite，`/data/agentpulse.db`（含用户、任务历史、事件流） |
| kubeconfig | `c:\Users\caiqiang\Desktop\hello_agents\.sealos\kubeconfig.yaml`（本地保管，不入库） |
| 访问方式 | HTTP 301 跳转 HTTPS |

---

## 3. 功能变更

### 3.1 后端

| 文件 | 变更 |
|---|---|
| `src/agentpulse/core/config.py` | 新增 `allow_registration` 配置（默认 `false`，环境变量 `ALLOW_REGISTRATION`） |
| `src/agentpulse/infra/db.py` | `users` 表新增 `disabled` 字段；启动时自动迁移旧库；用户查询返回停用状态 |
| `src/agentpulse/infra/auth.py` | 已登录用户被停用后，后续请求立即返回 401 |
| `src/agentpulse/api/web.py` | 新增 `GET /api/auth/config`、`POST /api/auth/register`、`POST /api/auth/password`；`PUT /api/users/{id}` 支持停用/启用；增加最后管理员保护与自我保护；首页响应加 `Cache-Control: no-cache` |

新增/调整接口：

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | `/api/auth/config` | 公开 | 返回 `{"allow_registration": bool}` |
| POST | `/api/auth/register` | 公开（受开关控制） | 注册普通用户，成功直接签发 token |
| POST | `/api/auth/password` | 登录用户 | 校验原密码后修改自己的密码 |
| PUT | `/api/users/{id}` | 管理员 | 支持 `role` / `password` / `disabled`，禁止修改自己角色或停用自己 |
| DELETE | `/api/users/{id}` | 管理员 | 不能删除自己；不能移除最后一个可用管理员 |

### 3.2 前端

| 文件 | 变更 |
|---|---|
| `web/index.html` | 登录卡片新增注册表单；登录页底部新增整行「注册新账号」按钮；删除「首次启动默认管理员 admin/admin123」说明；静态资源加 `?v=4` 版本号 |
| `web/app.js` | 注册/登录模式切换；顶栏新增「修改密码」入口；用户管理支持搜索、创建时间、最后登录、停用/启用 |
| `web/styles.css` | 注册按钮、用户列表状态标签、搜索框等样式 |

---

## 4. 部署过程

以下命令在项目目录 `AgentPulse/` 下执行，PowerShell 5.1 环境。

### 4.1 本地校验

- 使用临时 SQLite 库启动本地服务，验证注册、重名冲突、改密、停用后 401/403、重新启用、越权 403、管理员重置与删除、关闭注册时 403。
- 浏览器端到端验证：注册并自动登录、改密成功、管理员用户列表搜索与停用生效。
- 临时数据库与测试脚本在验证后已删除，未影响生产数据。

### 4.2 构建镜像

```powershell
docker build -t harbor.cloud.sealos.io/ns-0024h295/agentpulse:v2 .
# 后续前端调整构建 v3、v4，步骤相同，仅标签变化
docker build -t harbor.cloud.sealos.io/ns-0024h295/agentpulse:v4 .
```

### 4.3 推送镜像

Sealos 的 Harbor 需要认证。推送凭据不写在脚本里，而是从集群内已有的镜像拉取密钥 `harbor-registry-cred-hp-ns-0024h295` 中临时读取，使用独立的 `DOCKER_CONFIG` 目录，推送完成后立即删除该目录。

```powershell
$KUBECONFIG = "C:\Users\caiqiang\Desktop\hello_agents\.sealos\kubeconfig.yaml"
$dir = Join-Path $env:TEMP "ap-docker-config"
New-Item -ItemType Directory -Force $dir | Out-Null

kubectl --kubeconfig $KUBECONFIG -n ns-0024h295 get secret harbor-registry-cred-hp-ns-0024h295 -o json |
  python -c "import json,sys,base64,os; d=json.load(sys.stdin); cfg=base64.b64decode(d['data']['.dockerconfigjson']).decode(); open(os.path.join(os.environ['TEMP'],'ap-docker-config','config.json'),'w',encoding='utf-8').write(cfg)"

docker --config $dir push harbor.cloud.sealos.io/ns-0024h295/agentpulse:v4

Remove-Item -Recurse -Force $dir
```

> 安全约定：不输出、不提交任何凭据；临时配置目录使用后立即删除。

### 4.4 更新工作负载

```powershell
kubectl --kubeconfig $KUBECONFIG -n ns-0024h295 set image deployment/agentpulse agentpulse=harbor.cloud.sealos.io/ns-0024h295/agentpulse:v4
kubectl --kubeconfig $KUBECONFIG -n ns-0024h295 rollout status deployment/agentpulse --timeout=180s
```

输出 `deployment "agentpulse" successfully rolled out` 即发布成功。

### 4.5 开启自助注册

```powershell
kubectl --kubeconfig $KUBECONFIG -n ns-0024h295 set env deployment/agentpulse ALLOW_REGISTRATION=true
kubectl --kubeconfig $KUBECONFIG -n ns-0024h295 rollout status deployment/agentpulse --timeout=180s
```

关闭注册：

```powershell
kubectl --kubeconfig $KUBECONFIG -n ns-0024h295 set env deployment/agentpulse ALLOW_REGISTRATION=false
```

### 4.6 数据库迁移

新版本启动时自动执行 `ALTER TABLE users ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0`，旧库无需手工处理；迁移失败会被忽略（幂等），不影响启动。

---

## 5. 验证记录

### 5.1 接口验证

| 检查项 | 结果 |
|---|---|
| `GET /api/health` | `{"ok":true,"llm":false,"version":"0.2.0"}` |
| `GET /api/auth/config` | `{"allow_registration":true}` |
| `GET /` | HTTP 200，`Cache-Control: no-cache` |
| 未登录 `GET /api/users` | HTTP 401 |
| 页面是否仍含 `admin123` 说明 | 否 |
| 页面是否含「注册新账号」按钮 | 是 |

### 5.2 浏览器验证

- 登录页登录按钮下方显示整行「注册新账号」按钮。
- 点击后切换为注册表单，包含用户名、密码、确认密码三个字段与「注册并登录」按钮。
- 登录后顶栏显示「修改密码」入口，可打开改密抽屉。

### 5.3 容器状态

```text
NAME                          IMAGE                                              READY
agentpulse-84fdbb6648-xxxxx   harbor.cloud.sealos.io/ns-0024h295/agentpulse:v4   true
```

---

## 6. 版本演进

| 标签 | 内容 |
|---|---|
| `v1` | 初始部署：多用户 JWT 鉴权、任务历史持久化 |
| `v2` | 账户体系补齐：注册开关、自助改密、停用/启用、管理员用户管理增强 |
| `v3` | 登录页注册入口可用、移除默认管理员说明，开启 `ALLOW_REGISTRATION` |
| `v4` | 「注册新账号」按钮显性化、静态资源加版本号、首页禁用缓存 |

---

## 7. 常用运维

```powershell
$KUBECONFIG = "C:\Users\caiqiang\Desktop\hello_agents\.sealos\kubeconfig.yaml"

# 查看 Pod 与镜像
kubectl --kubeconfig $KUBECONFIG -n ns-0024h295 get pods -l app=agentpulse -o wide

# 实时日志
kubectl --kubeconfig $KUBECONFIG -n ns-0024h295 logs -f deployment/agentpulse

# 回滚到上一版本
kubectl --kubeconfig $KUBECONFIG -n ns-0024h295 rollout undo deployment/agentpulse

# 查看当前环境变量
kubectl --kubeconfig $KUBECONFIG -n ns-0024h295 get deployment agentpulse -o jsonpath="{.spec.template.spec.containers[0].env}"
```

健康检查：`GET /api/health` 无需鉴权，可直接用于探活与监控。

---

## 8. 注意事项

1. **公开注册已开启**：任何访问者都可注册普通用户账号。若仅内部使用，请将 `ALLOW_REGISTRATION` 设为 `false`。
2. **管理员密码**：登录页已不再展示默认账号说明，若线上仍使用 `admin/admin123`，请立即修改。
3. **AUTH_SECRET**：生产环境必须固定，否则重启后所有令牌失效。修改密码不会使旧令牌立即失效，令牌最长有效 7 天。
4. **单进程约束**：不要扩容副本数，否则任务状态与内存缓存会不一致。
5. **凭据管理**：kubeconfig 与 Harbor 凭据仅在本地使用，不要提交到仓库或写入文档。
6. **浏览器缓存**：发布后如仍看到旧界面，按 `Ctrl+F5` 强制刷新。新版本已通过资源版本号与首页 `no-cache` 降低此问题。
7. **数据备份**：定期备份 `/data/agentpulse.db`（用户与任务历史）与 `reports/` 目录。
