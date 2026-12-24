from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import socket
import threading
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from agent import CampusCareAgent
from rag import UPLOADS_DIR, get_rag
from store import SessionStore
from ticket_db import get_repo
from tools import execute_confirmed_action, tool_list_my_tickets
from tracer import Tracer

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

_agent: CampusCareAgent | None = None
MAX_UPLOAD_CHARS = 20000
MAX_UPLOADED_DOCS = 20


def get_agent() -> CampusCareAgent:
    global _agent
    if _agent is None:
        _agent = CampusCareAgent(rag=get_rag(), store=SessionStore(), tracer=Tracer())
    return _agent


@asynccontextmanager
async def lifespan(app: FastAPI):
    get_agent()
    yield


app = FastAPI(title="CampusCare 智能校园报修 Agent", version="2.2.0", lifespan=lifespan)


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=600)
    session_id: str = Field(default="default", min_length=1, max_length=64)
    last_ticket: int | None = Field(default=None, ge=1, lt=10**9)


class ClearRequest(BaseModel):
    session_id: str = Field(default="default", min_length=1, max_length=64)


class ActionConfirmRequest(BaseModel):
    session_id: str = Field(default="default", min_length=1, max_length=64)
    action_id: str = Field(..., min_length=4, max_length=64)


class KbUploadRequest(BaseModel):
    filename: str = Field(..., min_length=1, max_length=80)
    content: str = Field(..., min_length=10, max_length=MAX_UPLOAD_CHARS)


def _check_origin(request: Request) -> None:
    """同源校验，防止跨站请求伪造（兼容本机与公网反代域名）。"""
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    origin = request.headers.get("origin")
    if origin and host and origin not in {f"http://{host}", f"https://{host}"}:
        raise HTTPException(status_code=403, detail="仅支持同源请求")


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return fwd or (request.client.host if request.client else "local")


def _enforce_rate_limit(request: Request, session_id: str, limit: int | None = None) -> None:
    agent = get_agent()
    key = f"{_client_ip(request)}:{session_id}"
    allowed, count = agent.store.allow_request(key, limit=limit)
    if not allowed:
        raise HTTPException(status_code=429, detail=f"请求过于频繁（1 分钟内已达 {count} 次上限），请稍后再试。")


@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse((ROOT / "index.html").read_text(encoding="utf-8"))


@app.get("/health")
async def health():
    agent = get_agent()
    return {
        "status": "ok",
        "model": agent.model if agent._get_client() else "本地降级模式",
        "rag_chunks": len(agent.rag.chunks),
        "rag_docs": len(agent.rag.list_documents()),
        "embed_model": agent.rag.embed_model_name,
        "rerank_model": agent.rag.rerank_model_name,
        "store_backend": agent.store.backend,
        "daily_token_used": agent.store.tokens_used_today(),
        "daily_token_budget": agent.daily_token_budget,
        "tickets_backend": "Spring Boot 后端" if os.getenv("CAMPUSCARE_TOKEN") else "本地 SQLite 数据库",
    }


@app.get("/metrics")
async def metrics():
    agent = get_agent()
    m = agent.tracer.metrics()
    m["daily_token_used"] = agent.store.tokens_used_today()
    m["daily_token_budget"] = agent.daily_token_budget
    return m


@app.get("/traces")
async def traces(limit: int = 20):
    return {"traces": get_agent().tracer.recent(limit=limit)}


@app.get("/eval/report")
async def eval_report():
    """返回最近一次 60 组自动化评测的结构化结果，供前端监控面板展示。"""
    p = ROOT / "eval_report.json"
    if not p.exists():
        return {"available": False}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return {"available": True, **data}
    except Exception:
        return {"available": False}


@app.get("/tickets/mine")
async def my_tickets():
    return tool_list_my_tickets()


@app.post("/tickets/reset")
async def reset_demo_tickets(request: Request):
    """重置本地 SQLite 测试工单（连接外部 Spring 后端时禁用）。"""
    _check_origin(request)
    if os.getenv("CAMPUSCARE_TOKEN", "").strip():
        raise HTTPException(status_code=400, detail="连接真实 Spring 后端时不支持重置数据")
    get_repo().reset_demo()
    return {"ok": True}


@app.post("/actions/confirm")
async def confirm_action(req: ActionConfirmRequest, request: Request):
    """Human-in-the-Loop 第二阶段：用户点击确认后，取出一次性待确认操作并执行写库。"""
    _check_origin(request)
    _enforce_rate_limit(request, req.session_id)
    agent = get_agent()
    action = agent.store.pop_pending_action(req.session_id, req.action_id)
    if not action:
        raise HTTPException(status_code=404, detail="该操作确认卡已失效或已执行，请重新发起。")

    result = execute_confirmed_action(action, current_owner="demo-a")
    if result.get("ok"):
        agent.store.append_turn(req.session_id, f"[确认执行：{action.get('title')}]", result["message"])
        if result.get("ticket_id"):
            agent.store.update_slots(req.session_id, last_ticket=result["ticket_id"])
    return JSONResponse(result)


@app.post("/actions/cancel")
async def cancel_action(req: ActionConfirmRequest, request: Request):
    _check_origin(request)
    agent = get_agent()
    agent.store.pop_pending_action(req.session_id, req.action_id)
    return {"ok": True, "message": "已取消该待确认操作。"}


@app.get("/kb/docs")
async def list_kb_docs():
    agent = get_agent()
    return {"docs": agent.rag.list_documents(), "total_chunks": len(agent.rag.chunks)}


@app.post("/kb/upload")
async def upload_kb_doc(req: KbUploadRequest, request: Request):
    """知识库热更新：上传 .md/.txt 规章文档并增量写入 FAISS + BM25，同时失效旧 FAQ 缓存。"""
    _check_origin(request)
    _enforce_rate_limit(request, "kb_upload", limit=6)
    safe_stem = re.sub(r"[^0-9a-zA-Z\u4e00-\u9fa5_-]+", "_", Path(req.filename).stem).strip("_")
    if not safe_stem:
        raise HTTPException(status_code=400, detail="文件名不合法")

    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    target = UPLOADS_DIR / f"{safe_stem}.md"
    existing = list(UPLOADS_DIR.glob("*.md"))
    if not target.exists() and len(existing) >= MAX_UPLOADED_DOCS:
        raise HTTPException(status_code=400, detail=f"最多保留 {MAX_UPLOADED_DOCS} 份上传文档")

    target.write_text(req.content.strip() + "\n", encoding="utf-8")
    agent = get_agent()
    try:
        info = agent.rag.upsert_document(target)
    except ValueError as exc:
        target.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=str(exc))
    agent.store.clear_faq_cache()
    return {"ok": True, **info}


@app.post("/session/clear")
async def clear_session(req: ClearRequest, request: Request):
    _check_origin(request)
    get_agent().store.clear_session(req.session_id)
    return {"ok": True}


@app.post("/chat")
async def chat_sync(req: ChatRequest, request: Request):
    _check_origin(request)
    _enforce_rate_limit(request, req.session_id)
    msg = req.message.strip()
    if not msg:
        raise HTTPException(status_code=400, detail="问题不能为空")
    result = await get_agent().chat(message=msg, session_id=req.session_id, last_ticket=req.last_ticket)
    return JSONResponse(result)


@app.post("/chat/stream")
async def chat_stream(req: ChatRequest, request: Request):
    _check_origin(request)
    _enforce_rate_limit(request, req.session_id)
    msg = req.message.strip()
    if not msg:
        raise HTTPException(status_code=400, detail="问题不能为空")

    agent = get_agent()

    async def event_generator():
        try:
            async for ev in agent.stream_chat(message=msg, session_id=req.session_id, last_ticket=req.last_ticket):
                if await request.is_disconnected():
                    break
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
        except asyncio.CancelledError:
            return
        except Exception as exc:
            yield f"data: {json.dumps({'type': 'error', 'message': f'服务异常：{type(exc).__name__}'}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream; charset=utf-8",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


def _pick_free_port(host: str, preferred: int) -> int:
    for candidate in [preferred, preferred + 1, preferred + 2, 0]:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((host, candidate))
                return int(s.getsockname()[1])
            except OSError:
                continue
    return preferred


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="CampusCare 智能报修 Agent 服务")
    parser.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "8008")))
    parser.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    args = parser.parse_args()

    actual_port = _pick_free_port(args.host, args.port)
    url = f"http://{args.host}:{actual_port}/"
    if actual_port != args.port:
        print(f"Port {args.port} is busy, switched to {actual_port}.", flush=True)
    print(f"CampusCare Agent: {url}  (Ctrl+C to stop)", flush=True)
    if args.open:
        threading.Timer(2.5, webbrowser.open, args=(url,)).start()
    uvicorn.run(app, host=args.host, port=actual_port, log_level="warning")
