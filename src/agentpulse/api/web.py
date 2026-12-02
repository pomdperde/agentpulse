from __future__ import annotations

import asyncio
import gc
import json
import math
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from agentpulse.core import settings_store
from agentpulse.core.config import Settings
from agentpulse.infra import auth, db, k8s_metrics, system_metrics, user_settings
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
    topic: str = Field(default="", max_length=500)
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
    embedding_api_key: str | None = None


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


class UserSettingsUpdate(BaseModel):
    """用户级配置：字段为 None 表示不修改，空字符串表示清除。"""
    chat_api_key: str | None = None
    chat_base_url: str | None = Field(default=None, max_length=200)
    chat_model: str | None = Field(default=None, max_length=80)
    ncbi_api_key: str | None = None
    contact_email: str | None = Field(default=None, max_length=200)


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
    # 启动系统指标采集器（CPU/内存/磁盘/网络 + 阈值告警）
    collector = system_metrics.SystemMetricsCollector(disk_path=db_path.parent)
    await collector.start()
    try:
        yield
    finally:
        await collector.stop()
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
        # 模型与数据源配置按任务发起用户隔离，未配置模型 Key 时自动走规则模式
        settings = await user_settings.effective_for_user(state.user_id)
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
                # 必须等 _execute 收尾（push stream.end 后才把 task 置空）再结束，
                # 否则会在「status 已终态但 stream.end 尚未写入」的窗口提前关流，
                # 客户端收不到 stream.end，导致开始按钮一直处于禁用态。
                if state.status in {"done", "failed"} and state.task is None and sent >= len(state.events):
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


async def _resolve_run_owner_id(run_id: str) -> int | None:
    """任务发起者 ID，用于确定问答时应使用的用户级模型配置。"""
    state = runs.get(run_id)
    if state is not None:
        return state.user_id
    row = await db.get_run(run_id)
    return row["user_id"] if row else None


@app.post("/api/runs/{run_id}/ask")
async def ask_run(
    run_id: str, request: AskRequest, user: dict = Depends(auth.get_current_user)
) -> JSONResponse:
    await _check_run_access(run_id, user)
    run_dir = await _resolve_run_dir_async(run_id)
    if run_dir is None:
        raise HTTPException(status_code=404, detail="任务结果尚未就绪")
    owner_id = await _resolve_run_owner_id(run_id)
    settings = await user_settings.effective_for_user(owner_id)
    result = await qa.answer(request.question, run_dir, settings)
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
    if values.get("embedding_api_key"):
        if not _API_KEY_RE.fullmatch(values["embedding_api_key"]):
            raise HTTPException(status_code=400, detail="Embedding API Key 格式不正确")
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
    token = auth.create_token(user["id"], user["username"], user["role"], user["password_hash"])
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
    token = auth.create_token(user["id"], user["username"], user["role"], pw_hash)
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


# ---------- 用户级模型与数据源配置 ----------

@app.get("/api/user/settings")
async def get_user_settings(user: dict = Depends(auth.get_current_user)) -> JSONResponse:
    return JSONResponse(await user_settings.describe(user["id"]))


@app.put("/api/user/settings")
async def put_user_settings(
    payload: UserSettingsUpdate, user: dict = Depends(auth.get_current_user)
) -> JSONResponse:
    values = {
        key: (value.strip() if isinstance(value, str) else value)
        for key, value in payload.model_dump().items()
    }
    if values.get("chat_api_key") and not _API_KEY_RE.fullmatch(values["chat_api_key"]):
        raise HTTPException(status_code=400, detail="模型 API Key 格式不正确")
    if values.get("chat_base_url") and not _BASE_URL_RE.fullmatch(values["chat_base_url"]):
        raise HTTPException(status_code=400, detail="接口地址需以 http:// 或 https:// 开头")
    if values.get("chat_model") and not _MODEL_RE.fullmatch(values["chat_model"]):
        raise HTTPException(status_code=400, detail="模型名格式不正确")
    if values.get("ncbi_api_key") and not _KEY_RE.fullmatch(values["ncbi_api_key"]):
        raise HTTPException(status_code=400, detail="NCBI API Key 格式不正确")
    if values.get("contact_email") and not _EMAIL_RE.fullmatch(values["contact_email"]):
        raise HTTPException(status_code=400, detail="邮箱格式不正确")
    return JSONResponse(await user_settings.save(user["id"], **values))


@app.post("/api/user/settings/test-model")
async def test_user_model(
    user: dict = Depends(auth.get_current_user),
) -> JSONResponse:
    settings = await user_settings.effective_for_user(user["id"])
    if not settings.llm_enabled:
        return JSONResponse(
            {"ok": False, "message": "未配置模型 API Key，任务将走规则模式"}
        )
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


# ---------- 运维面板（仅管理员） ----------

_SYSTEM_METRIC_NAMES = (
    "cpu_percent",
    "mem_percent",
    "mem_used_mb",
    "mem_total_mb",
    "disk_percent",
    "disk_used_gb",
    "disk_total_gb",
    "net_recv_mbps",
    "net_sent_mbps",
)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _traffic_summary(rows: list[dict]) -> dict:
    total = len(rows)
    success = sum(1 for r in rows if r["status"] == "success")
    failed = sum(1 for r in rows if r["status"] == "failed")
    running = sum(1 for r in rows if r["status"] in {"queued", "running"})
    durations: list[float] = []
    for r in rows:
        start = _parse_iso(r["created_at"])
        finish = _parse_iso(r.get("finished_at"))
        if start and finish:
            durations.append((finish - start).total_seconds())
    avg = round(sum(durations) / len(durations), 1) if durations else 0.0
    return {
        "total": total,
        "success": success,
        "failed": failed,
        "running": running,
        "avg_duration_s": avg,
    }


async def _ops_traffic() -> dict:
    now = datetime.now()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = now - timedelta(days=7)
    daily_start = (now - timedelta(days=13)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    rows = await db.list_runs_since(daily_start.isoformat(timespec="seconds"))
    today_rows = [
        r for r in rows
        if _parse_iso(r["created_at"]) and _parse_iso(r["created_at"]) >= today_start
    ]
    week_rows = [
        r for r in rows
        if _parse_iso(r["created_at"]) and _parse_iso(r["created_at"]) >= week_start
    ]
    daily: dict[str, dict] = {}
    for i in range(14):
        day = (daily_start + timedelta(days=i)).date().isoformat()
        daily[day] = {"date": day, "total": 0, "failed": 0}
    for r in rows:
        ts = _parse_iso(r["created_at"])
        if not ts:
            continue
        day = ts.date().isoformat()
        if day in daily:
            daily[day]["total"] += 1
            if r["status"] == "failed":
                daily[day]["failed"] += 1
    return {
        "today": _traffic_summary(today_rows),
        "last_7d": _traffic_summary(week_rows),
        "daily": list(daily.values()),
    }


async def _ops_system_latest() -> dict:
    since = (datetime.now() - timedelta(hours=1)).isoformat(timespec="seconds")
    series = await db.get_metric_series(list(_SYSTEM_METRIC_NAMES), since)
    latest: dict[str, float] = {}
    last_ts = ""
    for sample in series:
        latest[sample["name"]] = sample["value"]
        if sample["ts"] > last_ts:
            last_ts = sample["ts"]
    return {"values": latest, "ts": last_ts}


@app.get("/api/ops/overview")
async def ops_overview(user: dict = Depends(auth.require_admin)) -> JSONResponse:
    system = await _ops_system_latest()
    traffic = await _ops_traffic()
    alerts = await db.recent_alerts(limit=20)
    open_alerts = [a for a in alerts if not a["resolved"]]
    active = sum(1 for r in runs.values() if r.status in {"queued", "running"})
    return JSONResponse(
        {
            "system": system,
            "traffic": traffic,
            "active_runs": active,
            "alerts": {"open": open_alerts, "recent": alerts},
            "ts": datetime.now().isoformat(timespec="seconds"),
        }
    )


@app.get("/api/ops/system-series")
async def ops_system_series(
    hours: int = 24,
    names: str = "",
    user: dict = Depends(auth.require_admin),
) -> JSONResponse:
    hours = max(1, min(24 * 30, hours))
    wanted = [n for n in names.split(",") if n] or list(_SYSTEM_METRIC_NAMES)
    since = (datetime.now() - timedelta(hours=hours)).isoformat(timespec="seconds")
    series = await db.get_metric_series(wanted, since)
    return JSONResponse({"since": since, "series": series})


def _percentile(sorted_values: list[float], p: float) -> float:
    """线性插值分位数，sorted_values 必须已升序。"""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return round(sorted_values[0], 1)
    rank = (len(sorted_values) - 1) * (p / 100.0)
    low, high = math.floor(rank), math.ceil(rank)
    if low == high:
        return round(sorted_values[int(rank)], 1)
    weight = rank - low
    return round(sorted_values[low] + (sorted_values[high] - sorted_values[low]) * weight, 1)


@app.get("/api/ops/task-durations")
async def ops_task_durations(
    hours: int = 168,
    limit: int = 10,
    user: dict = Depends(auth.require_admin),
) -> JSONResponse:
    """任务耗时分位数（P50/P95/P99）与最慢任务列表。"""
    hours = max(1, min(24 * 30, hours))
    limit = max(1, min(50, limit))
    since = (datetime.now() - timedelta(hours=hours)).isoformat(timespec="seconds")
    rows = await db.list_runs_since(since)

    durations: list[float] = []
    entries: list[dict] = []
    for row in rows:
        start = _parse_iso(row["created_at"])
        finish = _parse_iso(row.get("finished_at"))
        if not start or not finish:
            continue
        seconds = (finish - start).total_seconds()
        if seconds < 0:
            continue
        durations.append(seconds)
        entries.append(
            {
                "id": row["id"],
                "topic": row["topic"],
                "status": row["status"],
                "duration_s": round(seconds, 1),
                "created_at": row["created_at"],
                "finished_at": row.get("finished_at"),
                "fetched": row.get("fetched", 0),
                "kept": row.get("kept", 0),
            }
        )

    durations.sort()
    entries.sort(key=lambda e: e["duration_s"], reverse=True)
    percentiles = {
        "p50": _percentile(durations, 50),
        "p95": _percentile(durations, 95),
        "p99": _percentile(durations, 99),
        "avg": round(sum(durations) / len(durations), 1) if durations else 0.0,
        "max": round(durations[-1], 1) if durations else 0.0,
    }
    return JSONResponse(
        {
            "hours": hours,
            "sample_size": len(durations),
            "percentiles": percentiles,
            "slow": entries[:limit],
        }
    )


@app.get("/api/ops/pod")
async def ops_pod(user: dict = Depends(auth.require_admin)) -> JSONResponse:
    data = await k8s_metrics.get_pod_metrics()
    # 面板打开时把 Pod 用量也落一份时序，便于趋势图；无用量则跳过
    if data.get("available") and data.get("usage_available"):
        ts = datetime.now().isoformat(timespec="seconds")
        rows: list[tuple] = []
        for pod in data.get("pods", []):
            labels = json.dumps({"pod": pod["name"]}, ensure_ascii=False)
            if pod.get("cpu_milli") is not None:
                rows.append((ts, "k8s", "pod_cpu_milli", float(pod["cpu_milli"]), labels))
            if pod.get("mem_mib") is not None:
                rows.append((ts, "k8s", "pod_mem_mib", float(pod["mem_mib"]), labels))
        if rows:
            await db.insert_metric_samples(rows)
    return JSONResponse(data)


@app.get("/api/ops/alerts")
async def ops_alerts(
    limit: int = 50, user: dict = Depends(auth.require_admin)
) -> JSONResponse:
    limit = max(1, min(200, limit))
    return JSONResponse({"alerts": await db.recent_alerts(limit=limit)})


@app.post("/api/ops/alerts/{alert_id}/resolve")
async def ops_resolve_alert(
    alert_id: int, user: dict = Depends(auth.require_admin)
) -> JSONResponse:
    ok = await db.resolve_alert_by_id(alert_id)
    return JSONResponse({"ok": ok})


# ---------- Prometheus 兼容端点 ----------

def _prom_labels(labels: dict[str, str]) -> str:
    if not labels:
        return ""
    parts = []
    for key, value in labels.items():
        escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
        parts.append(f'{key}="{escaped}"')
    return "{" + ",".join(parts) + "}"


def _prom_line(name: str, value: float, labels: dict[str, str] | None = None) -> str:
    return f"{name}{_prom_labels(labels or {})} {value}"


@app.get("/metrics")
async def prometheus_metrics(request: Request, token: str = "") -> Response:
    """Prometheus 文本格式。配置 METRICS_TOKEN 后需以 ?token= 或 Bearer 令牌访问。"""
    cfg = Settings()
    if cfg.metrics_token:
        auth_header = request.headers.get("authorization", "")
        supplied = token or (
            auth_header[7:] if auth_header.lower().startswith("bearer ") else ""
        )
        if supplied != cfg.metrics_token:
            raise HTTPException(status_code=401, detail="需要有效的抓取令牌")

    lines: list[str] = []

    lines.append("# HELP agentpulse_up 服务存活标记")
    lines.append("# TYPE agentpulse_up gauge")
    lines.append(_prom_line("agentpulse_up", 1))

    lines.append("# HELP agentpulse_info 版本信息")
    lines.append("# TYPE agentpulse_info gauge")
    lines.append(_prom_line("agentpulse_info", 1, {"version": "0.2.0"}))

    system = await _ops_system_latest()
    values = system.get("values", {})
    _GB = 1024 ** 3
    _MB = 1024 ** 2
    system_metrics_map = [
        ("agentpulse_system_cpu_percent", "cpu_percent", 1.0),
        ("agentpulse_system_memory_percent", "mem_percent", 1.0),
        ("agentpulse_system_memory_used_bytes", "mem_used_mb", _MB),
        ("agentpulse_system_memory_total_bytes", "mem_total_mb", _MB),
        ("agentpulse_system_disk_percent", "disk_percent", 1.0),
        ("agentpulse_system_disk_used_bytes", "disk_used_gb", _GB),
        ("agentpulse_system_disk_total_bytes", "disk_total_gb", _GB),
        ("agentpulse_network_receive_bits_per_second", "net_recv_mbps", 1e6),
        ("agentpulse_network_transmit_bits_per_second", "net_sent_mbps", 1e6),
    ]
    for metric_name, source_name, scale in system_metrics_map:
        if source_name not in values:
            continue
        lines.append(f"# TYPE {metric_name} gauge")
        lines.append(_prom_line(metric_name, round(values[source_name] * scale, 2)))

    traffic = await _ops_traffic()
    lines.append("# HELP agentpulse_runs_total 任务数量（按时间窗与状态）")
    lines.append("# TYPE agentpulse_runs_total gauge")
    for window in ("today", "last_7d"):
        bucket = traffic.get(window, {})
        for status in ("success", "failed", "running"):
            lines.append(
                _prom_line(
                    "agentpulse_runs_total",
                    bucket.get(status, 0),
                    {"window": window, "status": status},
                )
            )

    durations = await ops_task_durations(hours=168, limit=1, user={"role": "admin"})
    duration_payload = json.loads(durations.body)
    lines.append("# HELP agentpulse_task_duration_seconds 近 7 天任务耗时分布")
    lines.append("# TYPE agentpulse_task_duration_seconds gauge")
    for quantile, key in ((0.5, "p50"), (0.95, "p95"), (0.99, "p99")):
        lines.append(
            _prom_line(
                "agentpulse_task_duration_seconds",
                duration_payload["percentiles"][key],
                {"quantile": str(quantile)},
            )
        )

    try:
        pod_data = await k8s_metrics.get_pod_metrics()
    except Exception:  # noqa: BLE001
        pod_data = {"available": False, "pods": []}
    if pod_data.get("available"):
        lines.append("# HELP agentpulse_pod_ready Pod 就绪状态")
        lines.append("# TYPE agentpulse_pod_ready gauge")
        lines.append("# HELP agentpulse_pod_restarts_total Pod 容器重启次数")
        lines.append("# TYPE agentpulse_pod_restarts_total gauge")
        if pod_data.get("usage_available"):
            lines.append("# HELP agentpulse_pod_cpu_millicores Pod CPU 用量")
            lines.append("# TYPE agentpulse_pod_cpu_millicores gauge")
            lines.append("# HELP agentpulse_pod_memory_bytes Pod 内存用量")
            lines.append("# TYPE agentpulse_pod_memory_bytes gauge")
        for pod in pod_data.get("pods", []):
            labels = {"pod": pod["name"]}
            lines.append(_prom_line("agentpulse_pod_ready", 1 if pod["ready"] else 0, labels))
            lines.append(_prom_line("agentpulse_pod_restarts_total", pod["restarts"], labels))
            if pod_data.get("usage_available") and pod.get("cpu_milli") is not None:
                lines.append(_prom_line("agentpulse_pod_cpu_millicores", pod["cpu_milli"], labels))
            if pod_data.get("usage_available") and pod.get("mem_mib") is not None:
                lines.append(
                    _prom_line("agentpulse_pod_memory_bytes", round(pod["mem_mib"] * _MB), labels)
                )

    open_alerts = [a for a in await db.recent_alerts(limit=200) if not a["resolved"]]
    lines.append("# HELP agentpulse_alerts_open 未恢复告警数量")
    lines.append("# TYPE agentpulse_alerts_open gauge")
    lines.append(_prom_line("agentpulse_alerts_open", len(open_alerts)))

    return Response(
        "\n".join(lines) + "\n",
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})


app.mount("/assets", StaticFiles(directory=WEB_DIR), name="assets")


def serve(port: int = 8123, host: str = "127.0.0.1") -> None:
    import uvicorn

    uvicorn.run(app, host=host, port=port, log_level="info")
