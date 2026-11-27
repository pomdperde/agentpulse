from __future__ import annotations

import asyncio
import gc
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from agentpulse.core import settings_store
from agentpulse.core.config import Settings
from agentpulse.infra import auth, db
from agentpulse.pipeline import cleanup, qa
from agentpulse.infra.http import HttpClient, HttpError
from agentpulse.infra.llm import LLMClient
from agentpulse.pipeline.orchestrator import ALL_SOURCES, Pipeline
from agentpulse.infra.sources import NCBI_ESEARCH
from agentpulse.core.taxonomy import (
    FIELDS,
    FIELD_SOURCES,
    TOPIC_PRESETS,
    children_of,
    find_node,
    find_subfield,
    node_hotspots,
    subfield_hotspots,
    subfields_of,
)

ROOT = Path(__file__).resolve().parents[3]
WEB_DIR = ROOT / "web"
REPORT_ROOT = ROOT / "reports"


class RunRequest(BaseModel):
    topic: str = Field(default="", max_length=80)
    topics: list[str] | None = Field(default=None, max_length=5)
    days: int | None = Field(default=None, ge=1, le=3650)
    max_papers: int | None = Field(default=None, ge=1, le=200)
    sources: list[str] | None = None
    field: str | None = None
    subfield: str | None = None
    subfield3: str | None = None
    venue: str | None = Field(default=None, max_length=80)
    ieee_only: bool = False
    offline: bool = False
    no_llm: bool = False


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=300)


class CleanupRequest(BaseModel):
    keep: int = Field(default=20, ge=0, le=5000)
    days: int | None = Field(default=None, ge=1, le=3650)
    dry_run: bool = False


class SettingsUpdate(BaseModel):
    ncbi_api_key: str | None = None
    chat_api_key: str | None = None
    chat_base_url: str | None = None
    chat_model: str | None = None
    contact_email: str | None = None


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class RegisterRequest(BaseModel):
    username: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9_\-\u4e00-\u9fff]+$")
    password: str = Field(min_length=6, max_length=128)


class ChangePasswordRequest(BaseModel):
    old_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=6, max_length=128)


class CreateUserRequest(BaseModel):
    username: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9_\-\u4e00-\u9fff]+$")
    password: str = Field(min_length=6, max_length=128)
    role: str = Field(default="user", pattern=r"^(admin|user)$")


class UpdateUserRequest(BaseModel):
    role: str | None = Field(default=None, pattern=r"^(admin|user)$")
    password: str | None = Field(default=None, min_length=6, max_length=128)
    disabled: bool | None = None


_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_API_KEY_RE = re.compile(r"^\S{8,200}$")
_BASE_URL_RE = re.compile(r"^https?://[^\s]{4,200}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9._:\-/]{2,80}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_test_hits: dict[str, list[float]] = {}


@dataclass
class RunState:
    id: str
    topic: str
    user_id: int | None = None
    status: str = "queued"
    events: list[dict] = field(default_factory=list)
    signal: asyncio.Event = field(default_factory=asyncio.Event)
    run_dir: Path | None = None
    error: str | None = None
    task: asyncio.Task | None = None
    _seq: int = 0
    _pending_writes: list[asyncio.Task] = field(default_factory=list)

    def push(self, record: dict) -> None:
        self.events.append(record)
        self.signal.set()
        # 异步落库：seq 已在入队前确定，读取时按 seq 排序保证顺序
        self._seq += 1
        t = asyncio.create_task(db.append_event(self.id, self._seq, record))
        self._pending_writes.append(t)

    async def flush_writes(self) -> None:
        """等待所有待落库的事件写入完成。"""
        pending = [t for t in self._pending_writes if not t.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._pending_writes.clear()


runs: dict[str, RunState] = {}
MAX_RUNS = 12


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动时初始化数据库并清理超限历史
    settings = settings_store.effective_settings()
    db_path = ROOT / settings.db_path
    db.init_db(db_path)
    # 首次启动创建默认管理员
    await db.ensure_default_admin()
    # 启动时把还在 running/queued 的任务标记为 failed（进程重启后无法恢复执行）
    await _mark_stale_runs_failed()
    yield
    db.close_db()


async def _mark_stale_runs_failed() -> None:
    """重启后，DB 里 queued/running 的任务实际已中断，标记为 failed。"""
    recent = await db.list_runs(limit=50)
    for row in recent:
        if row["status"] in {"queued", "running"}:
            await db.update_run_status(
                row["id"], "failed", error="服务重启，任务中断"
            )


app = FastAPI(title="AgentPulse", version="0.2.0", lifespan=lifespan)


def _trim_runs() -> None:
    """只保留最近若干个已完成任务，避免事件与结果长期驻留内存。"""
    if len(runs) <= MAX_RUNS:
        return
    finished = sorted(
        (state for state in runs.values() if state.status in {"done", "failed"}),
        key=lambda state: state.id,
    )
    excess = len(runs) - MAX_RUNS
    for state in finished:
        if excess <= 0:
            break
        runs.pop(state.id, None)
        excess -= 1


async def _execute(state: RunState, request: RunRequest) -> None:
    state.status = "running"
    await db.update_run_status(state.id, "running")
    try:
        settings = settings_store.effective_settings()
        days = request.days or settings.default_days
        max_papers = request.max_papers or settings.max_papers
        sources = [
            s for s in (request.sources or list(ALL_SOURCES)) if s in ALL_SOURCES
        ] or list(ALL_SOURCES)

        pipeline = Pipeline(
            settings,
            REPORT_ROOT,
            no_llm=request.no_llm,
            offline=request.offline,
            listener=state.push,
        )
        state.run_dir = await pipeline.run(
            topics=request.topics or [request.topic.strip()],
            days=days,
            sources=sources,
            max_papers=max_papers,
            field=request.field or None,
            subfield=request.subfield or None,
            subfield3=request.subfield3 or None,
            venue=(request.venue or "").strip() or None,
            ieee_only=request.ieee_only,
        )
        state.status = "done"
        state.push({"event": "run.complete", "status": "done", "run_dir": str(state.run_dir)})
        # 从事件流提取统计信息落库
        fetched, kept, llm_used = _extract_stats(state.events)
        await db.update_run_status(
            state.id, "done", run_dir=str(state.run_dir), finished=True,
            fetched=fetched, kept=kept, llm_used=llm_used,
        )
    except Exception as exc:
        state.status = "failed"
        state.error = f"{type(exc).__name__}: {exc}"
        state.push({"event": "run.failed", "status": "failed", "error": state.error})
        await db.update_run_status(state.id, "failed", error=state.error, finished=True)
    finally:
        state.push({"event": "stream.end"})
        state.signal.set()
        await state.flush_writes()
        state.task = None
        _trim_runs()
        gc.collect()


def _extract_stats(events: list[dict]) -> tuple[int, int, bool]:
    """从事件流中提取 fetched / kept / llm_used 统计。"""
    fetched = 0
    kept = 0
    llm_used = False
    for ev in events:
        name = ev.get("event")
        if name == "topic.done":
            fetched += int(ev.get("fetched", 0))
        elif name == "run.done":
            kept = int(ev.get("kept", 0))
            llm_used = bool(ev.get("llm_calls", 0))
    return fetched, kept, llm_used


async def _check_run_access(run_id: str, user: dict) -> None:
    """校验当前用户是否有权访问该任务（管理员可访问全部，普通用户只能访问自己的）。"""
    if auth.is_admin(user):
        return
    state = runs.get(run_id)
    if state is not None:
        if state.user_id != user["id"]:
            raise HTTPException(status_code=403, detail="无权访问该任务")
        return
    row = await db.get_run(run_id)
    if row is None:
        raise HTTPException(status_code=404, detail="run not found")
    if row["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="无权访问该任务")


@app.post("/api/runs")
async def create_run(
    request: RunRequest,
    user: dict = Depends(auth.get_current_user),
) -> JSONResponse:
    topics = [t.strip() for t in (request.topics or [request.topic]) if t and t.strip()]
    topics = list(dict.fromkeys(topics))[:5]
    if not topics:
        raise HTTPException(status_code=400, detail="至少需要一个研究主题")
    if any(len(t) > 80 for t in topics):
        raise HTTPException(status_code=400, detail="单个主题不能超过 80 个字符")
    if request.field and request.field not in FIELDS:
        raise HTTPException(status_code=400, detail=f"未知学科门类：{request.field}")
    if request.subfield:
        if not request.field:
            raise HTTPException(status_code=400, detail="选择二级学科前需先选择一级学科门类")
        if find_subfield(request.field, request.subfield) is None:
            raise HTTPException(status_code=400, detail=f"未知二级学科：{request.subfield}")
    if request.subfield3:
        if not request.field or not request.subfield:
            raise HTTPException(status_code=400, detail="选择三级学科前需先选择二级学科")
        if find_node(request.field, (request.subfield, request.subfield3)) is None:
            raise HTTPException(status_code=400, detail=f"未知三级学科：{request.subfield3}")
    run_id = uuid.uuid4().hex[:12]
    state = RunState(id=run_id, topic=" / ".join(topics), user_id=user["id"])
    runs[run_id] = state
    # 落库：保存请求参数以便重启后可追溯
    await db.insert_run(
        run_id,
        topic=" / ".join(topics),
        params=request.model_dump(),
        sources=request.sources,
        days=request.days,
        field=request.field,
        user_id=user["id"],
    )
    state.task = asyncio.create_task(_execute(state, request))
    return JSONResponse({"id": run_id, "status": state.status}, status_code=202)


@app.get("/api/runs")
async def list_runs(user: dict = Depends(auth.get_current_user)) -> JSONResponse:
    is_admin = auth.is_admin(user)
    filter_uid = None if is_admin else user["id"]
    # 内存中活跃任务（queued/running）优先，再合并 DB 历史
    active = {
        r.id: {
            "id": r.id,
            "topic": r.topic,
            "status": r.status,
            "events": len(r.events),
            "error": r.error,
        }
        for r in runs.values()
        if is_admin or r.user_id == user["id"]
    }
    historical = await db.list_runs(
        limit=settings_store.effective_settings().max_history, user_id=filter_uid
    )
    items: list[dict] = []
    seen: set[str] = set()
    for row in historical:
        if row["id"] in active:
            items.append(active[row["id"]])
        else:
            items.append({
                "id": row["id"],
                "topic": row["topic"],
                "status": row["status"],
                "events": row["kept"],
                "error": row["error"],
                "fetched": row["fetched"],
                "kept": row["kept"],
                "llm_used": row["llm_used"],
                "created_at": row["created_at"],
            })
        seen.add(row["id"])
    for rid, item in active.items():
        if rid not in seen:
            items.append(item)
    return JSONResponse({"items": items})


@app.get("/api/runs/{run_id}")
async def get_run(
    run_id: str, user: dict = Depends(auth.get_current_user)
) -> JSONResponse:
    await _check_run_access(run_id, user)
    state = runs.get(run_id)
    if state is not None:
        return JSONResponse(
            {
                "id": state.id,
                "topic": state.topic,
                "status": state.status,
                "error": state.error,
                "report_url": f"/api/runs/{state.id}/report" if state.run_dir else None,
                "events": len(state.events),
            }
        )
    row = await db.get_run(run_id)
    if row is None:
        raise HTTPException(status_code=404, detail="run not found")
    return JSONResponse(
        {
            "id": row["id"],
            "topic": row["topic"],
            "status": row["status"],
            "error": row["error"],
            "report_url": f"/api/runs/{row['id']}/report" if row["run_dir"] else None,
            "events": 0,
            "fetched": row["fetched"],
            "kept": row["kept"],
            "llm_used": row["llm_used"],
            "created_at": row["created_at"],
            "finished_at": row["finished_at"],
        }
    )


@app.get("/api/runs/{run_id}/events")
async def stream_events(
    run_id: str, user: dict = Depends(auth.get_current_user)
) -> StreamingResponse:
    await _check_run_access(run_id, user)
    state = runs.get(run_id)
    if state is not None:
        async def generate():
            sent = 0
            while True:
                while sent < len(state.events):
                    record = state.events[sent]
                    sent += 1
                    yield f"data: {json.dumps(record, ensure_ascii=False)}\n\n"
                    if record.get("event") == "stream.end":
                        return
                if state.status in {"done", "failed"} and sent >= len(state.events):
                    return
                state.signal.clear()
                try:
                    await asyncio.wait_for(state.signal.wait(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # 历史任务：从 DB 一次性回放事件
    row = await db.get_run(run_id)
    if row is None:
        raise HTTPException(status_code=404, detail="run not found")
    events = await db.get_events(run_id)

    async def generate_historical():
        for record in events:
            yield f"data: {json.dumps(record, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        generate_historical(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/runs/{run_id}/report")
async def get_report(
    run_id: str, user: dict = Depends(auth.get_current_user)
) -> FileResponse:
    await _check_run_access(run_id, user)
    run_dir = await _resolve_run_dir_async(run_id)
    if run_dir is None:
        raise HTTPException(status_code=404, detail="report not ready")
    path = run_dir / "report.html"
    if not path.exists():
        raise HTTPException(status_code=404, detail="report not found")
    return FileResponse(path, media_type="text/html")


async def _resolve_run_dir_async(run_id: str) -> Path | None:
    state = runs.get(run_id)
    if state is not None and state.run_dir is not None:
        return state.run_dir
    row = await db.get_run(run_id)
    if row and row["run_dir"]:
        return Path(row["run_dir"])
    return None


@app.post("/api/runs/{run_id}/ask")
async def ask_run(
    run_id: str, request: AskRequest, user: dict = Depends(auth.get_current_user)
) -> JSONResponse:
    await _check_run_access(run_id, user)
    run_dir = await _resolve_run_dir_async(run_id)
    if run_dir is None:
        raise HTTPException(status_code=404, detail="任务结果尚未就绪")
    result = await qa.answer(
        request.question, run_dir, settings_store.effective_settings()
    )
    return JSONResponse(result)


@app.post("/api/cleanup")
async def cleanup_reports(
    request: CleanupRequest, user: dict = Depends(auth.require_admin)
) -> JSONResponse:
    active: set[Path] = set()
    for state in runs.values():
        if state.status != "running":
            continue
        if state.run_dir:
            active.add(state.run_dir)
        for event in state.events:
            value = event.get("run_dir")
            if value:
                active.add(Path(value))

    result = cleanup.clean(
        REPORT_ROOT,
        keep=request.keep,
        days=request.days,
        dry_run=request.dry_run,
        exclude=active,
    )
    removed_names = {path.name for path in result.removed}
    # 同步清理 DB 中对应已删除的报告记录（按 run_dir 目录名匹配）
    if not request.dry_run and removed_names:
        all_runs = await db.list_runs(limit=5000)
        for row in all_runs:
            if row["run_dir"] and Path(row["run_dir"]).name in removed_names:
                await db.delete_run(row["id"])
    return JSONResponse(
        {
            "removed": len(result.removed),
            "kept": len(result.kept),
            "freed_mb": round(result.freed_bytes / 1024 / 1024, 1),
            "names": [path.name for path in result.removed[:10]],
            "dry_run": result.dry_run,
        }
    )


@app.get("/api/subfields")
async def list_subfields(
    field: str = "", parent: str = "", user: dict = Depends(auth.get_current_user)
) -> JSONResponse:
    if field and field not in FIELDS:
        raise HTTPException(status_code=400, detail="未知学科门类")
    if parent:
        if not field:
            raise HTTPException(status_code=400, detail="查询三级学科前需选择学科门类")
        if find_subfield(field, parent) is None:
            raise HTTPException(status_code=400, detail="未知二级学科")
        nodes = children_of(field, parent)
    else:
        nodes = subfields_of(field)
    return JSONResponse(
        {
            "field": field,
            "parent": parent,
            "subfields": [
                {"name": node.name, "hotspots": [label for label, _ in node.hotspots]}
                for node in nodes
            ],
        }
    )


@app.get("/api/topics")
async def topics(
    field: str = "", subfield: str = "", subfield3: str = "",
    user: dict = Depends(auth.get_current_user),
) -> JSONResponse:
    if field and field not in FIELDS:
        raise HTTPException(status_code=400, detail="未知学科门类")
    if subfield3:
        if not field or not subfield:
            raise HTTPException(status_code=400, detail="选择三级学科前需先选择二级学科")
        hotspots = node_hotspots(field, (subfield, subfield3))
        if not hotspots:
            raise HTTPException(status_code=400, detail="未知三级学科")
        return JSONResponse(
            {"field": field, "subfield": subfield, "subfield3": subfield3, "topics": hotspots}
        )
    if subfield:
        if not field:
            raise HTTPException(status_code=400, detail="选择二级学科前需先选择学科门类")
        hotspots = subfield_hotspots(field, subfield)
        if not hotspots:
            raise HTTPException(status_code=400, detail="未知二级学科")
        return JSONResponse(
            {"field": field, "subfield": subfield, "subfield3": "", "topics": hotspots}
        )
    return JSONResponse(
        {
            "field": field,
            "subfield": "",
            "subfield3": "",
            "topics": list(TOPIC_PRESETS.get(field, TOPIC_PRESETS[""])),
        }
    )


@app.get("/api/sources")
async def list_sources(
    field: str = "", user: dict = Depends(auth.get_current_user)
) -> JSONResponse:
    if field and field not in FIELDS:
        raise HTTPException(status_code=400, detail="未知学科门类")
    return JSONResponse(
        {
            "field": field,
            "sources": list(FIELD_SOURCES.get(field, FIELD_SOURCES[""])),
            "all": list(ALL_SOURCES),
        }
    )


@app.get("/api/settings")
async def get_settings(user: dict = Depends(auth.require_admin)) -> JSONResponse:
    return JSONResponse(settings_store.describe())


@app.put("/api/settings")
async def put_settings(
    payload: SettingsUpdate, user: dict = Depends(auth.require_admin)
) -> JSONResponse:
    values = {
        key: (value.strip() if isinstance(value, str) else value)
        for key, value in payload.model_dump().items()
    }
    if values.get("ncbi_api_key"):
        if not _KEY_RE.fullmatch(values["ncbi_api_key"]):
            raise HTTPException(status_code=400, detail="NCBI API Key 格式不正确")
    if values.get("chat_api_key"):
        if not _API_KEY_RE.fullmatch(values["chat_api_key"]):
            raise HTTPException(status_code=400, detail="模型 API Key 格式不正确")
    if values.get("chat_base_url"):
        if not _BASE_URL_RE.fullmatch(values["chat_base_url"]):
            raise HTTPException(status_code=400, detail="接口地址需以 http:// 或 https:// 开头")
    if values.get("chat_model"):
        if not _MODEL_RE.fullmatch(values["chat_model"]):
            raise HTTPException(status_code=400, detail="模型名格式不正确")
    if values.get("contact_email"):
        if not _EMAIL_RE.fullmatch(values["contact_email"]):
            raise HTTPException(status_code=400, detail="邮箱格式不正确")
    try:
        return JSONResponse(settings_store.update(values))
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/settings/test-model")
async def test_model(user: dict = Depends(auth.require_admin)) -> JSONResponse:
    settings = settings_store.effective_settings()
    if not settings.llm_enabled:
        return JSONResponse({"ok": False, "message": "未配置模型 API Key，先保存后再测试"})
    client = LLMClient(settings)
    try:
        await asyncio.wait_for(
            client.chat("You are a health check service. Reply with OK only.", "ping"),
            timeout=30,
        )
        return JSONResponse({"ok": True, "model": settings.chat_model, "message": "模型可用"})
    except asyncio.TimeoutError:
        return JSONResponse({"ok": False, "message": "模型响应超时（30s）"})
    except Exception as exc:
        return JSONResponse(
            {"ok": False, "message": f"{type(exc).__name__}: {exc}"[:160]}
        )
    finally:
        await client.close()


@app.post("/api/settings/test")
async def test_settings(
    request: Request, user: dict = Depends(auth.require_admin)
) -> JSONResponse:
    client_ip = request.client.host if request.client else "unknown"
    now = time.monotonic()
    hits = [t for t in _test_hits.get(client_ip, []) if now - t < 60]
    if len(hits) >= 5:
        _test_hits[client_ip] = hits
        raise HTTPException(status_code=429, detail="测试过于频繁，请稍后再试")
    hits.append(now)
    _test_hits[client_ip] = hits

    settings = settings_store.effective_settings()
    params = {
        "db": "pubmed",
        "term": "agent memory",
        "retmode": "json",
        "retmax": 0,
        "tool": "agentpulse",
    }
    if settings.contact_email:
        params["email"] = settings.contact_email
    if settings.ncbi_api_key:
        params["api_key"] = settings.ncbi_api_key

    try:
        async with HttpClient(timeout=15, retries=1) as http:
            data = await http.get_json(NCBI_ESEARCH, params=params)
    except HttpError as exc:
        friendly = {
            400: "密钥无效或参数被拒绝（HTTP 400）",
            401: "密钥未通过鉴权（HTTP 401）",
            403: "请求被拒绝（HTTP 403）",
            429: "上游限流（HTTP 429），请稍后再试",
        }.get(exc.status, f"上游返回 HTTP {exc.status}")
        return JSONResponse({"ok": False, "status": exc.status, "message": friendly})
    except Exception:
        return JSONResponse({"ok": False, "message": "网络请求失败，请检查网络或代理"})

    total = int(((data.get("esearchresult") or {}).get("count")) or 0)
    return JSONResponse(
        {
            "ok": True,
            "total": total,
            "rate_limit": "10/s" if settings.ncbi_api_key else "3/s",
        }
    )


@app.get("/api/health")
async def health() -> JSONResponse:
    settings = settings_store.effective_settings()
    return JSONResponse({"ok": True, "llm": settings.llm_enabled, "version": app.version})


# ---------- 鉴权 ----------

@app.get("/api/auth/config")
async def auth_config() -> JSONResponse:
    """公开配置：登录页据此决定是否展示注册入口。"""
    return JSONResponse({"allow_registration": bool(Settings().allow_registration)})


@app.post("/api/auth/login")
async def login(payload: LoginRequest) -> JSONResponse:
    user = await db.get_user_by_username(payload.username.strip())
    if user is None:
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if not auth.verify_password(payload.password, user["password_hash"], user["salt"]):
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if user.get("disabled"):
        raise HTTPException(status_code=403, detail="账号已被停用，请联系管理员")
    token = auth.create_token(user["id"], user["username"], user["role"])
    await db.update_user(user["id"], last_login_at=db._now())
    return JSONResponse(
        {
            "token": token,
            "user": {
                "id": user["id"],
                "username": user["username"],
                "role": user["role"],
                "disabled": bool(user.get("disabled")),
            },
        }
    )


@app.post("/api/auth/register")
async def register(payload: RegisterRequest) -> JSONResponse:
    if not Settings().allow_registration:
        raise HTTPException(status_code=403, detail="当前未开放注册，请联系管理员创建账号")
    username = payload.username.strip()
    if await db.get_user_by_username(username) is not None:
        raise HTTPException(status_code=409, detail="用户名已存在")
    pw_hash, salt = auth.hash_password(payload.password)
    uid = await db.create_user(username, pw_hash, salt, role="user")
    await db.update_user(uid, last_login_at=db._now())
    user = await db.get_user(uid)
    token = auth.create_token(user["id"], user["username"], user["role"])
    return JSONResponse({"token": token, "user": user}, status_code=201)


@app.post("/api/auth/password")
async def change_password(
    payload: ChangePasswordRequest, user: dict = Depends(auth.get_current_user)
) -> JSONResponse:
    record = await db.get_user_with_secret(user["id"])
    if record is None:
        raise HTTPException(status_code=401, detail="用户不存在")
    if not auth.verify_password(payload.old_password, record["password_hash"], record["salt"]):
        raise HTTPException(status_code=400, detail="原密码不正确")
    if payload.old_password == payload.new_password:
        raise HTTPException(status_code=400, detail="新密码不能与原密码相同")
    pw_hash, salt = auth.hash_password(payload.new_password)
    await db.update_user(user["id"], password_hash=pw_hash, salt=salt)
    return JSONResponse({"ok": True})


@app.get("/api/auth/me")
async def me(user: dict = Depends(auth.get_current_user)) -> JSONResponse:
    return JSONResponse(user)


# ---------- 用户管理（管理员） ----------

async def _ensure_not_last_admin(target: dict, removing_admin: bool) -> None:
    """阻止移除最后一个可用管理员（改角色/停用/删除时校验）。"""
    if not removing_admin:
        return
    users = await db.list_users()
    remaining = sum(
        1
        for u in users
        if u["role"] == "admin" and not u["disabled"] and u["id"] != target["id"]
    )
    if remaining == 0:
        raise HTTPException(status_code=400, detail="至少需要保留一个可用的管理员")


@app.get("/api/users")
async def list_users(user: dict = Depends(auth.require_admin)) -> JSONResponse:
    return JSONResponse({"items": await db.list_users()})


@app.post("/api/users")
async def create_user(
    payload: CreateUserRequest, user: dict = Depends(auth.require_admin)
) -> JSONResponse:
    existing = await db.get_user_by_username(payload.username)
    if existing is not None:
        raise HTTPException(status_code=409, detail="用户名已存在")
    pw_hash, salt = auth.hash_password(payload.password)
    uid = await db.create_user(payload.username, pw_hash, salt, role=payload.role)
    created = await db.get_user(uid)
    return JSONResponse(created, status_code=201)


@app.put("/api/users/{user_id}")
async def update_user(
    user_id: int,
    payload: UpdateUserRequest,
    user: dict = Depends(auth.require_admin),
) -> JSONResponse:
    target = await db.get_user(user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    if user_id == user["id"] and (payload.role is not None or payload.disabled is not None):
        raise HTTPException(status_code=400, detail="不能修改自己的角色或停用自己")
    fields: dict = {}
    if payload.role is not None:
        fields["role"] = payload.role
    if payload.disabled is not None:
        fields["disabled"] = 1 if payload.disabled else 0
    if payload.password is not None:
        pw_hash, salt = auth.hash_password(payload.password)
        fields["password_hash"] = pw_hash
        fields["salt"] = salt

    loses_admin = (
        target["role"] == "admin"
        and not target["disabled"]
        and (fields.get("role", "admin") != "admin" or bool(fields.get("disabled", 0)))
    )
    await _ensure_not_last_admin(target, loses_admin)

    if fields:
        await db.update_user(user_id, **fields)
    return JSONResponse(await db.get_user(user_id))


@app.delete("/api/users/{user_id}")
async def delete_user(
    user_id: int, user: dict = Depends(auth.require_admin)
) -> JSONResponse:
    if user_id == user["id"]:
        raise HTTPException(status_code=400, detail="不能删除自己")
    target = await db.get_user(user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    await _ensure_not_last_admin(
        target, target["role"] == "admin" and not target["disabled"]
    )
    await db.delete_user(user_id)
    return JSONResponse({"ok": True})


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})


app.mount("/assets", StaticFiles(directory=WEB_DIR), name="assets")


def serve(port: int = 8123, host: str = "127.0.0.1") -> None:
    import uvicorn

    uvicorn.run(app, host=host, port=port, log_level="info")
