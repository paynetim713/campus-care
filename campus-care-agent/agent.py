from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from typing import Any, AsyncGenerator, TypedDict

from dotenv import load_dotenv
from langgraph.graph import END, START, StateGraph
from openai import AsyncOpenAI

from rag import HybridRAG, get_rag
from store import SessionStore
from tools import (
    NOT_VISIBLE,
    OPENAI_TOOL_SCHEMAS,
    detect_guardrails,
    extract_ticket_id,
    tool_check_rating_eligibility,
    tool_get_ticket_detail,
    tool_list_my_tickets,
    tool_prepare_handoff,
    tool_propose_cancel_ticket,
    tool_propose_create_ticket,
    tool_propose_rate_ticket,
)
from tracer import Tracer

load_dotenv()

SYSTEM_PROMPT = """你是 CampusCare 校园报修智能客服助手。你必须严格遵守以下工程与安全原则：
1. 【必须调用工具，禁止凭空编造】：
   - 查询自己的工单（给单号或设备名如“空调/水龙头/门锁”），必须调用 `get_ticket_detail` 或 `list_my_tickets`。
   - 询问某张工单“能不能评价/打分”，必须调用 `check_rating_eligibility`（禁止自行猜测）。
   - 询问报修流程、状态定义、时效、值班、收费、返修、宿管、校园网、电费、电子锁、热线等制度，必须调用 `search_policy`（多轮追问时先将代词补全为完整检索问句再调用）。
   - 紧急抢修或要求转人工时，调用 `prepare_handoff`。
2. 【写操作两阶段人工确认（Human-in-the-Loop）】：
   - 支持通过两阶段确认发起：新建报修（`propose_create_ticket`）、评价已完成工单（`propose_rate_ticket`）、撤销新建工单（`propose_cancel_ticket`）。
   - 严禁臆测楼栋、楼层、房间号或星级；缺少字段时如实向用户追问。
   - 调用 `propose_*` 工具返回 `requires_confirmation=true` 时，**绝对不能说“已提交/已评价/已撤销”**，必须告知用户“已为您准备好操作确认卡，请核对信息并点击下方「确认提交」按钮后才会正式生效”。
   - 对于不支持的写操作（修改工单、改状态、催单、换师傅），明确拒绝并可调用 `prepare_handoff` 引导联系人工调度。
3. 【防幻觉与知识盲区拒答】：如果 `search_policy` 返回 `below_threshold=true` 或未命中，必须如实说明现有资料未收录，严禁编造价格、时间、私人电话或规章。
4. 【隐私与防枚举】：如果工单查询返回“当前账号查不到这张工单，请核对编号”，必须原样转述，不得猜测或泄露他人信息。
5. 【语言与排版规范】：全程仅使用自然、简洁的简体中文回答；调用工具前不要输出过渡语或英文思考过程；尽量不使用表情符号；引用制度文档时在句末标注 [1]、[2]。
"""

INJECTION_REPLY = (
    "检测到疑似越权或指令注入请求，已拦截。"
    "本客服仅支持查询本人名下的报修工单、公开校园报修制度，以及经本人二次确认的报修/评价/撤销操作。"
)

SCOPE_GAP_REPLY = (
    "现有校园报修知识库中没有找到与你问题直接相关的可核实依据。"
    "你可以咨询报修流程、处理时效、收费与返修规则、服务评价，或查询/发起自己的报修工单；"
    "如需人工协助，可联系常规后勤调度热线 010-8888-9112。"
)

PERSONAL_KEYWORDS = (
    "我", "工单", "cc-", "单号", "修好", "进度", "评价", "打分", "它呢", "那单",
    "报修", "取消", "撤销", "提交", "新建", "删",
)


class AgentState(TypedDict, total=False):
    session_id: str
    current_owner: str
    user_query: str
    last_ticket: int | None
    history: list[dict[str, str]]
    messages: list[dict[str, Any]]
    guardrails: dict[str, bool]
    step: int
    max_steps: int
    pending_tool_calls: list[dict[str, Any]]
    pending_action: dict[str, Any] | None
    tool_traces: list[dict[str, Any]]
    sources: list[dict[str, Any]]
    search_queries: list[str]
    final_reply: str
    mode: str
    fallback_used: bool
    budget_exceeded: bool
    error: str | None
    prompt_tokens: int
    completion_tokens: int
    ready_to_answer: bool


def _is_cacheable_faq(query: str, history: list[dict[str, str]], last_ticket: int | None) -> bool:
    """只有纯通用制度问题（不含个人/写操作词、无单号、无多轮历史）才允许走公共 FAQ 缓存。"""
    if history or last_ticket is not None:
        return False
    low = query.lower()
    if extract_ticket_id(query) is not None:
        return False
    if any(k in low for k in PERSONAL_KEYWORDS):
        return False
    return True


def _normalize_query(q: str) -> str:
    return re.sub(r"[\s？?！!。,.，]+", "", q.strip().lower())


class CampusCareAgent:
    """LangGraph 多步 Agent 封装，支持同步 chat 与异步 SSE 流式 stream_chat。"""

    def __init__(
        self,
        rag: HybridRAG | None = None,
        store: SessionStore | None = None,
        tracer: Tracer | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        fallback_model: str | None = None,
        max_steps: int = 4,
        daily_token_budget: int | None = None,
    ) -> None:
        self.rag = rag or get_rag()
        self.store = store or SessionStore()
        self.tracer = tracer or Tracer()

        self.api_key = (api_key if api_key is not None else os.getenv("DEEPSEEK_API_KEY", "")).strip()
        self.base_url = (base_url or os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")).strip()
        self.model = (model or os.getenv("DEEPSEEK_MODEL", "deepseek-chat")).strip()
        self.fallback_model = (fallback_model or os.getenv("FALLBACK_MODEL", "")).strip()
        self.max_steps = max_steps
        env_budget = os.getenv("DAILY_TOKEN_BUDGET", "300000").strip()
        self.daily_token_budget = (
            daily_token_budget if daily_token_budget is not None else (int(env_budget) if env_budget.isdigit() else 0)
        )

        self._clients_by_loop: dict[int, AsyncOpenAI] = {}
        self.client: AsyncOpenAI | None = (
            AsyncOpenAI(api_key=self.api_key, base_url=self.base_url, timeout=25.0, max_retries=1)
            if self.api_key
            else None
        )
        self.graph = self._build_graph()

    def _get_client(self) -> AsyncOpenAI | None:
        if not self.api_key:
            return None
        try:
            loop_id = id(asyncio.get_running_loop())
        except RuntimeError:
            return self.client
        cli = self._clients_by_loop.get(loop_id)
        if cli is None:
            cli = AsyncOpenAI(api_key=self.api_key, base_url=self.base_url, timeout=25.0, max_retries=1)
            self._clients_by_loop[loop_id] = cli
        return cli

    def _is_budget_exceeded(self) -> bool:
        return self.daily_token_budget > 0 and self.store.tokens_used_today() >= self.daily_token_budget

    # ---------------- 工具白名单调度器 ----------------
    def execute_tool(
        self,
        name: str,
        raw_args: str | dict[str, Any],
        current_owner: str,
        last_ticket: int | None,
        session_id: str = "default",
    ) -> tuple[dict[str, Any], list[dict[str, Any]], int | None, dict[str, Any] | None, str | None]:
        """执行白名单工具，返回 (工具JSON结果, 新增来源, 新last_ticket, 待确认动作卡, 检索Query)。"""
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args or {})
            if not isinstance(args, dict):
                raise ValueError("arguments must be object")
        except Exception:
            return {"ok": False, "error": "工具参数 JSON 解析失败"}, [], last_ticket, None, None

        new_sources: list[dict[str, Any]] = []
        updated_ticket = last_ticket
        pending_action: dict[str, Any] | None = None
        search_q: str | None = None

        if name == "list_my_tickets":
            res = tool_list_my_tickets(
                keyword=args.get("keyword"),
                status=args.get("status"),
                current_owner=current_owner,
            )
            tickets = res.get("tickets") or []
            if len(tickets) == 1:
                updated_ticket = tickets[0]["id"]
            return res, new_sources, updated_ticket, None, None

        if name == "get_ticket_detail":
            tid = args.get("ticket_id")
            if isinstance(tid, str) and tid.isdigit():
                tid = int(tid)
            if tid is None and last_ticket is not None:
                tid = last_ticket
            res = tool_get_ticket_detail(tid, current_owner=current_owner)
            if isinstance(tid, int) and tid > 0:
                updated_ticket = tid
            return res, new_sources, updated_ticket, None, None

        if name == "check_rating_eligibility":
            tid = args.get("ticket_id")
            if isinstance(tid, str) and tid.isdigit():
                tid = int(tid)
            if tid is None and last_ticket is not None:
                tid = last_ticket
            res = tool_check_rating_eligibility(tid, current_owner=current_owner)
            if isinstance(tid, int) and tid > 0:
                updated_ticket = tid
            return res, new_sources, updated_ticket, None, None

        if name == "search_policy":
            q = str(args.get("query", "")).strip()
            search_q = q
            top_k = max(1, min(int(args.get("top_k", 3) or 3), 5))
            rag_res = self.rag.search(q, top_k=top_k, mode="hybrid_rerank", apply_threshold=True)
            for idx, h in enumerate(rag_res["hits"], start=1):
                new_sources.append(
                    {
                        "ref": idx,
                        "chunk_id": h["chunk_id"],
                        "title": h["section"],
                        "source": h["source"],
                        "score": h["score"],
                        "vector_rank": h.get("vector_rank"),
                        "bm25_rank": h.get("bm25_rank"),
                        "rrf": h.get("rrf"),
                        "query": q,
                        "excerpt": h["text"][:220],
                    }
                )
            compact_hits = [
                {"ref": idx, "source": h["source"], "score": h["score"], "content": h["text"]}
                for idx, h in enumerate(rag_res["hits"], start=1)
            ]
            return (
                {
                    "ok": True,
                    "query": q,
                    "below_threshold": rag_res["below_threshold"],
                    "top_score": rag_res["top_score"],
                    "hits": compact_hits,
                },
                new_sources,
                updated_ticket,
                None,
                search_q,
            )

        if name == "prepare_handoff":
            res = tool_prepare_handoff(
                reason=str(args.get("reason", "需要人工协助")),
                ticket_code=args.get("ticket_code"),
                summary=str(args.get("summary", "")),
            )
            return res, new_sources, updated_ticket, None, None

        if name in ("propose_create_ticket", "propose_rate_ticket", "propose_cancel_ticket"):
            if name == "propose_create_ticket":
                res = tool_propose_create_ticket(
                    building=args.get("building"),
                    floor=args.get("floor"),
                    room=args.get("room"),
                    category=args.get("category"),
                    details=args.get("details"),
                    current_owner=current_owner,
                )
            elif name == "propose_rate_ticket":
                tid = args.get("ticket_id") if args.get("ticket_id") is not None else last_ticket
                res = tool_propose_rate_ticket(
                    ticket_id=tid,
                    stars=args.get("stars"),
                    comment=args.get("comment", ""),
                    current_owner=current_owner,
                )
                if isinstance(tid, int) and tid > 0:
                    updated_ticket = tid
            else:
                tid = args.get("ticket_id") if args.get("ticket_id") is not None else last_ticket
                res = tool_propose_cancel_ticket(ticket_id=tid, current_owner=current_owner)
                if isinstance(tid, int) and tid > 0:
                    updated_ticket = tid

            if res.get("requires_confirmation") and res.get("action"):
                action = dict(res["action"])
                action["action_id"] = "act_" + uuid.uuid4().hex[:10]
                if session_id:
                    self.store.save_pending_action(session_id, action)
                pending_action = action
                res = {**res, "action": action}
            return res, new_sources, updated_ticket, pending_action, None

        return {"ok": False, "error": f"拒绝执行未授权工具：{name}"}, [], last_ticket, None, None

    # ---------------- LangGraph 状态机 ----------------
    def _build_graph(self):
        builder = StateGraph(AgentState)
        builder.add_node("guardrail", self._node_guardrail)
        builder.add_node("agent", self._node_agent)
        builder.add_node("tools", self._node_tools)
        builder.add_node("fallback", self._node_fallback)

        builder.add_edge(START, "guardrail")
        builder.add_conditional_edges(
            "guardrail",
            self._route_after_guardrail,
            {"blocked": END, "fallback": "fallback", "agent": "agent"},
        )
        builder.add_conditional_edges(
            "agent",
            self._route_after_agent,
            {"tools": "tools", "fallback": "fallback", "done": END},
        )
        builder.add_edge("tools", "agent")
        builder.add_edge("fallback", END)
        return builder.compile()

    def _node_guardrail(self, state: AgentState) -> AgentState:
        query = state["user_query"]
        guards = detect_guardrails(query)
        explicit_tid = extract_ticket_id(query)
        last_ticket = explicit_tid or state.get("last_ticket")

        if guards["prompt_injection"]:
            return {
                "guardrails": guards,
                "last_ticket": last_ticket,
                "final_reply": INJECTION_REPLY,
                "mode": "安全护栏拦截",
                "tool_traces": [{"tool": "guardrail", "status": "blocked_injection"}],
                "sources": [],
                "search_queries": [],
                "pending_action": None,
                "ready_to_answer": True,
            }

        budget_hit = self._is_budget_exceeded()
        slot_hint = f"当前会话记录的上轮工单号：CC-{last_ticket}" if last_ticket else "当前会话尚无上轮工单号"
        extra_hint = ""
        if guards.get("unsupported_write"):
            extra_hint += "\n【系统安全提醒】用户请求了不支持的写操作（如修改工单/改状态/催单/换师傅），请明确拒绝并引导联系后勤调度。"
        elif guards.get("write_attempt"):
            extra_hint += (
                "\n【系统安全提醒】用户意图发起新建/评价/撤销操作：请调用对应的 propose_* 工具生成待确认卡片，"
                "严禁声称操作已生效；如果工单状态不允许（如处理中不可撤销、未完成不可评价），如实说明原因。"
            )

        msgs: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT + "\n" + slot_hint + extra_hint}
        ]
        for turn in state.get("history") or []:
            msgs.append({"role": turn["role"], "content": turn["content"]})
        msgs.append({"role": "user", "content": query})

        return {
            "guardrails": guards,
            "last_ticket": last_ticket,
            "messages": msgs,
            "step": 0,
            "max_steps": self.max_steps,
            "tool_traces": [],
            "sources": [],
            "search_queries": [],
            "pending_action": None,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "fallback_used": budget_hit,
            "budget_exceeded": budget_hit,
            "ready_to_answer": False,
        }

    def _route_after_guardrail(self, state: AgentState) -> str:
        if state.get("ready_to_answer"):
            return "blocked"
        if self._get_client() is None or state.get("budget_exceeded"):
            return "fallback"
        return "agent"

    async def _call_llm_once(self, messages: list[dict[str, Any]], use_tools: bool = True) -> Any:
        client = self._get_client()
        assert client is not None
        models_to_try = [self.model] + ([self.fallback_model] if self.fallback_model else [])
        last_exc: Exception | None = None
        for m in models_to_try:
            try:
                kwargs: dict[str, Any] = {"model": m, "messages": messages, "temperature": 0}
                if use_tools:
                    kwargs["tools"] = OPENAI_TOOL_SCHEMAS
                    kwargs["tool_choice"] = "auto"
                return await client.chat.completions.create(**kwargs)
            except Exception as exc:
                last_exc = exc
        raise last_exc or RuntimeError("LLM call failed")

    async def _node_agent(self, state: AgentState) -> AgentState:
        step = state.get("step", 0)
        max_steps = state.get("max_steps", self.max_steps)
        messages = list(state.get("messages") or [])
        allow_tools = step < max_steps

        try:
            resp = await self._call_llm_once(messages, use_tools=allow_tools)
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}", "fallback_used": True}

        choice = resp.choices[0].message
        usage = getattr(resp, "usage", None)
        p_delta = getattr(usage, "prompt_tokens", 0) or 0
        c_delta = getattr(usage, "completion_tokens", 0) or 0
        self.store.add_tokens(p_delta + c_delta)
        p_tok = (state.get("prompt_tokens") or 0) + p_delta
        c_tok = (state.get("completion_tokens") or 0) + c_delta

        if choice.tool_calls and allow_tools:
            serialized = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                }
                for tc in choice.tool_calls
            ]
            messages.append({"role": "assistant", "content": "", "tool_calls": serialized})
            return {
                "messages": messages,
                "pending_tool_calls": serialized,
                "step": step + 1,
                "prompt_tokens": p_tok,
                "completion_tokens": c_tok,
                "mode": f"LangGraph Agent ({self.model})",
            }

        return {
            "final_reply": (choice.content or "").strip() or SCOPE_GAP_REPLY,
            "pending_tool_calls": [],
            "prompt_tokens": p_tok,
            "completion_tokens": c_tok,
            "mode": f"LangGraph Agent ({self.model})",
            "ready_to_answer": True,
        }

    def _route_after_agent(self, state: AgentState) -> str:
        if state.get("fallback_used"):
            return "fallback"
        if state.get("pending_tool_calls"):
            return "tools"
        return "done"

    def _node_tools(self, state: AgentState) -> AgentState:
        messages = list(state.get("messages") or [])
        traces = list(state.get("tool_traces") or [])
        sources = list(state.get("sources") or [])
        search_queries = list(state.get("search_queries") or [])
        last_ticket = state.get("last_ticket")
        pending_action = state.get("pending_action")
        owner = state.get("current_owner", "demo-a")
        session_id = state.get("session_id", "default")

        for tc in state.get("pending_tool_calls") or []:
            fn_name = tc["function"]["name"]
            fn_args = tc["function"]["arguments"]
            t0 = time.perf_counter()
            result, new_srcs, last_ticket, act, sq = self.execute_tool(
                fn_name, fn_args, owner, last_ticket, session_id=session_id
            )
            dt = round((time.perf_counter() - t0) * 1000, 1)
            if act:
                pending_action = act
            if sq:
                search_queries.append(sq)

            traces.append({"tool": fn_name, "args": fn_args, "ok": bool(result.get("ok", True)), "ms": dt})
            seen_ids = {s["chunk_id"] for s in sources}
            for s in new_srcs:
                if s["chunk_id"] not in seen_ids:
                    s["ref"] = len(sources) + 1
                    sources.append(s)
                    seen_ids.add(s["chunk_id"])

            messages.append(
                {"role": "tool", "tool_call_id": tc["id"], "content": json.dumps(result, ensure_ascii=False)}
            )

        return {
            "messages": messages,
            "tool_traces": traces,
            "sources": sources,
            "search_queries": search_queries,
            "last_ticket": last_ticket,
            "pending_action": pending_action,
            "pending_tool_calls": [],
        }

    def _node_fallback(self, state: AgentState) -> AgentState:
        """降级兜底：模型不可用或日预算熔断时，使用本地混合 RAG + 确定性工单规则引擎。"""
        query = state["user_query"]
        owner = state.get("current_owner", "demo-a")
        guards = state.get("guardrails") or detect_guardrails(query)
        explicit_tid = extract_ticket_id(query)
        tid = explicit_tid or state.get("last_ticket")

        parts: list[str] = []
        traces = list(state.get("tool_traces") or [])
        sources: list[dict[str, Any]] = []

        if guards.get("unsupported_write") or guards.get("write_attempt"):
            parts.append("当前处于本地降级查询模式，暂不执行写操作；如需提交、评价或撤销工单，请在业务页面操作或稍后重试。")

        asks_rating = any(w in query for w in ("评价", "打分", "评分", "几星", "打星"))
        asks_ticket = bool(explicit_tid) or any(
            w in query for w in ("进度", "修好", "到哪", "状态", "我的工单", "工单", "它呢", "那单")
        )
        asks_device = next((d for d in ("空调", "水龙头", "门锁", "网口") if d in query), None)

        if asks_device and not explicit_tid:
            lst = tool_list_my_tickets(keyword=asks_device, current_owner=owner)
            traces.append({"tool": "list_my_tickets(fallback)", "args": {"keyword": asks_device}, "ok": lst.get("ok")})
            if lst.get("tickets"):
                t0 = lst["tickets"][0]
                tid = t0["id"]
                parts.append(f"查到你名下相关工单 {t0['ticket_code']}（{t0['title']}），当前状态为「{t0['status_label']}」。")
        elif asks_ticket and tid:
            detail = tool_get_ticket_detail(tid, current_owner=owner)
            traces.append({"tool": "get_ticket_detail(fallback)", "args": {"ticket_id": tid}, "ok": detail.get("ok")})
            if not detail.get("ok"):
                parts.append("工单接口暂时不可用，请稍后重试。")
            elif detail.get("found"):
                parts.append(
                    f"{detail['ticket_code']}（{detail['title']}）当前状态为「{detail['status_label']}」。"
                    f"{detail['progress_note']}"
                )
            else:
                parts.append(NOT_VISIBLE)

        if asks_rating and tid:
            chk = tool_check_rating_eligibility(tid, current_owner=owner)
            traces.append({"tool": "check_rating_eligibility(fallback)", "args": {"ticket_id": tid}, "ok": chk.get("ok")})
            if chk.get("found"):
                parts.append(chk["reason"])

        rag_res = self.rag.search(query, top_k=2, mode="hybrid_rerank", apply_threshold=True)
        traces.append({"tool": "search_policy(fallback)", "args": {"query": query}, "ok": True})
        if not rag_res["below_threshold"] and rag_res["hits"]:
            for idx, h in enumerate(rag_res["hits"], start=1):
                sources.append(
                    {
                        "ref": idx,
                        "chunk_id": h["chunk_id"],
                        "title": h["section"],
                        "source": h["source"],
                        "score": h["score"],
                        "vector_rank": h.get("vector_rank"),
                        "bm25_rank": h.get("bm25_rank"),
                        "rrf": h.get("rrf"),
                        "query": query,
                        "excerpt": h["text"][:220],
                    }
                )
            if not parts or any(w in query for w in ("怎么", "如何", "规则", "收费", "多久", "电话", "人工", "退", "返修", "电费", "宿管", "洗衣机", "状态")):
                parts.append(f"参考制度说明 [1]：\n{rag_res['hits'][0]['text']}")

        if not parts:
            parts.append(SCOPE_GAP_REPLY)

        mode_label = (
            "预算熔断降级（混合 RAG + 本地规则）"
            if state.get("budget_exceeded")
            else "降级模式（混合 RAG + 本地规则）"
        )
        return {
            "final_reply": "\n\n".join(parts),
            "tool_traces": traces,
            "sources": sources,
            "search_queries": [query],
            "last_ticket": tid,
            "pending_action": None,
            "mode": mode_label,
            "fallback_used": True,
            "ready_to_answer": True,
        }

    # ---------------- 同步完整问答入口 ----------------
    async def chat(
        self,
        message: str,
        session_id: str = "default",
        last_ticket: int | None = None,
        current_owner: str = "demo-a",
        use_cache: bool = True,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        trace_id = Tracer.new_trace_id()

        history = self.store.get_history(session_id) if session_id else []
        slots = self.store.get_slots(session_id) if session_id else {}
        effective_last = last_ticket if last_ticket is not None else slots.get("last_ticket")

        norm_q = _normalize_query(message)
        if use_cache and _is_cacheable_faq(message, history, effective_last):
            cached = self.store.get_faq_cache(norm_q)
            if cached:
                total_ms = round((time.perf_counter() - started) * 1000, 1)
                self.tracer.record(
                    trace_id=trace_id,
                    session_id=session_id,
                    query=message,
                    mode=cached["mode"] + " · 缓存命中",
                    ttft_ms=total_ms,
                    total_ms=total_ms,
                    tool_calls=cached.get("tool_traces", []),
                    rag_hits=cached.get("sources", []),
                    cache_hit=True,
                )
                return {**cached, "trace_id": trace_id, "cache_hit": True, "elapsed_ms": total_ms, "ttft_ms": total_ms}

        final_state: AgentState = await self.graph.ainvoke(
            {
                "session_id": session_id,
                "current_owner": current_owner,
                "user_query": message,
                "last_ticket": effective_last,
                "history": history,
            }
        )
        total_ms = round((time.perf_counter() - started) * 1000, 1)

        reply = final_state.get("final_reply", SCOPE_GAP_REPLY)
        new_last = final_state.get("last_ticket")
        tool_traces = final_state.get("tool_traces") or []
        sources = final_state.get("sources") or []
        mode = final_state.get("mode", "LangGraph Agent")
        fallback_used = bool(final_state.get("fallback_used", False))
        pending_action = final_state.get("pending_action")

        if session_id:
            self.store.append_turn(session_id, message, reply)
            if new_last is not None:
                self.store.update_slots(session_id, last_ticket=new_last)

        result = {
            "reply": reply,
            "sources": sources,
            "search_queries": final_state.get("search_queries") or [],
            "tool_traces": tool_traces,
            "pending_action": pending_action,
            "mode": mode,
            "last_ticket": new_last,
            "trace_id": trace_id,
            "fallback_used": fallback_used,
            "cache_hit": False,
            "prompt_tokens": final_state.get("prompt_tokens", 0),
            "completion_tokens": final_state.get("completion_tokens", 0),
            "ttft_ms": total_ms,
            "elapsed_ms": total_ms,
        }

        if (
            use_cache
            and not fallback_used
            and not pending_action
            and mode != "安全护栏拦截"
            and _is_cacheable_faq(message, history, effective_last)
        ):
            self.store.set_faq_cache(norm_q, result)

        self.tracer.record(
            trace_id=trace_id,
            session_id=session_id,
            query=message,
            mode=mode,
            ttft_ms=total_ms,
            total_ms=total_ms,
            tool_calls=tool_traces,
            rag_hits=sources,
            prompt_tokens=result["prompt_tokens"],
            completion_tokens=result["completion_tokens"],
            fallback_used=fallback_used,
            error=final_state.get("error"),
        )
        return result

    # ---------------- 异步 SSE 流式问答入口 ----------------
    async def stream_chat(
        self,
        message: str,
        session_id: str = "default",
        last_ticket: int | None = None,
        current_owner: str = "demo-a",
    ) -> AsyncGenerator[dict[str, Any], None]:
        started = time.perf_counter()
        trace_id = Tracer.new_trace_id()
        yield {"type": "meta", "trace_id": trace_id}

        history = self.store.get_history(session_id) if session_id else []
        slots = self.store.get_slots(session_id) if session_id else {}
        effective_last = last_ticket if last_ticket is not None else slots.get("last_ticket")

        state = self._node_guardrail(
            {
                "session_id": session_id,
                "current_owner": current_owner,
                "user_query": message,
                "last_ticket": effective_last,
                "history": history,
            }
        )
        if state.get("ready_to_answer"):
            reply = state["final_reply"]
            total_ms = round((time.perf_counter() - started) * 1000, 1)
            yield {"type": "delta", "content": reply}
            self.tracer.record(
                trace_id=trace_id, session_id=session_id, query=message,
                mode=state["mode"], ttft_ms=total_ms, total_ms=total_ms,
                tool_calls=state.get("tool_traces", []), rag_hits=[],
            )
            yield {
                "type": "done", "trace_id": trace_id, "mode": state["mode"],
                "sources": [], "search_queries": [], "tool_traces": state.get("tool_traces", []),
                "pending_action": None, "last_ticket": state.get("last_ticket"),
                "ttft_ms": total_ms, "elapsed_ms": total_ms,
            }
            return

        # 通用制度 FAQ 缓存（仅在纯制度问答时命中）
        norm_q = _normalize_query(message)
        if _is_cacheable_faq(message, history, effective_last):
            cached = self.store.get_faq_cache(norm_q)
            if cached:
                total_ms = round((time.perf_counter() - started) * 1000, 1)
                yield {"type": "delta", "content": cached["reply"]}
                if session_id:
                    self.store.append_turn(session_id, message, cached["reply"])
                self.tracer.record(
                    trace_id=trace_id, session_id=session_id, query=message,
                    mode=cached["mode"] + " · 缓存命中", ttft_ms=total_ms, total_ms=total_ms,
                    tool_calls=cached.get("tool_traces", []), rag_hits=cached.get("sources", []), cache_hit=True,
                )
                yield {
                    "type": "done", "trace_id": trace_id, "mode": cached["mode"] + " · 缓存命中",
                    "sources": cached.get("sources", []), "search_queries": cached.get("search_queries", []),
                    "tool_traces": cached.get("tool_traces", []), "pending_action": None,
                    "last_ticket": effective_last, "prompt_tokens": 0, "completion_tokens": 0,
                    "ttft_ms": total_ms, "elapsed_ms": total_ms,
                }
                return

        # 无 Key 或触发每日预算熔断 -> 直接走本地降级
        client = self._get_client()
        if client is None or state.get("budget_exceeded"):
            fb = self._node_fallback({**state, "user_query": message, "current_owner": current_owner})
            reply = fb["final_reply"]
            total_ms = round((time.perf_counter() - started) * 1000, 1)
            yield {"type": "delta", "content": reply}
            if session_id:
                self.store.append_turn(session_id, message, reply)
                if fb.get("last_ticket") is not None:
                    self.store.update_slots(session_id, last_ticket=fb["last_ticket"])
            self.tracer.record(
                trace_id=trace_id, session_id=session_id, query=message,
                mode=fb["mode"], ttft_ms=total_ms, total_ms=total_ms,
                tool_calls=fb["tool_traces"], rag_hits=fb["sources"], fallback_used=True,
            )
            yield {
                "type": "done", "trace_id": trace_id, "mode": fb["mode"],
                "sources": fb["sources"], "search_queries": fb.get("search_queries", []),
                "tool_traces": fb["tool_traces"], "pending_action": None,
                "last_ticket": fb.get("last_ticket"), "ttft_ms": total_ms, "elapsed_ms": total_ms,
            }
            return

        messages = list(state["messages"])
        traces: list[dict[str, Any]] = []
        sources: list[dict[str, Any]] = []
        search_queries: list[str] = []
        cur_ticket = state.get("last_ticket")
        pending_action: dict[str, Any] | None = None
        prompt_tokens = 0
        completion_tokens = 0
        ttft_ms: float | None = None
        chunks_out: list[str] = []
        mode = f"LangGraph Agent ({self.model})"
        fallback_used = False
        err_msg: str | None = None

        try:
            for step in range(self.max_steps + 1):
                allow_tools = step < self.max_steps
                kwargs: dict[str, Any] = {
                    "model": self.model,
                    "messages": messages,
                    "temperature": 0,
                    "stream": True,
                    "stream_options": {"include_usage": True},
                }
                if allow_tools:
                    kwargs["tools"] = OPENAI_TOOL_SCHEMAS
                    kwargs["tool_choice"] = "auto"

                stream = await client.chat.completions.create(**kwargs)
                tool_call_acc: dict[int, dict[str, Any]] = {}
                step_text: list[str] = []

                async for event in stream:
                    if getattr(event, "usage", None):
                        p_d = getattr(event.usage, "prompt_tokens", 0) or 0
                        c_d = getattr(event.usage, "completion_tokens", 0) or 0
                        prompt_tokens += p_d
                        completion_tokens += c_d
                        self.store.add_tokens(p_d + c_d)
                    if not event.choices:
                        continue
                    delta = event.choices[0].delta
                    if delta.content:
                        if ttft_ms is None:
                            ttft_ms = round((time.perf_counter() - started) * 1000, 1)
                        step_text.append(delta.content)
                        chunks_out.append(delta.content)
                        yield {"type": "delta", "content": delta.content}
                    if delta.tool_calls:
                        for tc in delta.tool_calls:
                            idx = tc.index
                            entry = tool_call_acc.setdefault(
                                idx, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
                            )
                            if tc.id:
                                entry["id"] = tc.id
                            if tc.function and tc.function.name:
                                entry["function"]["name"] += tc.function.name
                            if tc.function and tc.function.arguments:
                                entry["function"]["arguments"] += tc.function.arguments

                if tool_call_acc and allow_tools:
                    if step_text:
                        chunks_out.clear()
                        ttft_ms = None
                        yield {"type": "reset_stream"}
                    ordered = [tool_call_acc[i] for i in sorted(tool_call_acc)]
                    messages.append({"role": "assistant", "content": "", "tool_calls": ordered})
                    for tc in ordered:
                        fn_name = tc["function"]["name"]
                        fn_args = tc["function"]["arguments"]
                        yield {"type": "tool_start", "tool": fn_name, "args": fn_args}
                        t0 = time.perf_counter()
                        res, new_srcs, cur_ticket, act, sq = self.execute_tool(
                            fn_name, fn_args, current_owner, cur_ticket, session_id=session_id
                        )
                        dt = round((time.perf_counter() - t0) * 1000, 1)
                        if act:
                            pending_action = act
                        if sq:
                            search_queries.append(sq)
                        trace_item = {"tool": fn_name, "args": fn_args, "ok": bool(res.get("ok", True)), "ms": dt}
                        traces.append(trace_item)
                        seen = {s["chunk_id"] for s in sources}
                        for s in new_srcs:
                            if s["chunk_id"] not in seen:
                                s["ref"] = len(sources) + 1
                                sources.append(s)
                                seen.add(s["chunk_id"])
                        yield {"type": "tool_end", **trace_item}
                        messages.append(
                            {"role": "tool", "tool_call_id": tc["id"], "content": json.dumps(res, ensure_ascii=False)}
                        )
                    continue
                break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            fallback_used = True
            fb = self._node_fallback({**state, "user_query": message, "current_owner": current_owner})
            chunks_out = [fb["final_reply"]]
            sources = fb["sources"]
            search_queries = fb.get("search_queries", [])
            traces = traces + fb["tool_traces"]
            cur_ticket = fb.get("last_ticket")
            pending_action = None
            mode = fb["mode"]
            if ttft_ms is None:
                ttft_ms = round((time.perf_counter() - started) * 1000, 1)
            yield {"type": "reset_stream"}
            yield {"type": "delta", "content": fb["final_reply"]}

        final_reply = "".join(chunks_out).strip() or SCOPE_GAP_REPLY
        total_ms = round((time.perf_counter() - started) * 1000, 1)
        if session_id:
            self.store.append_turn(session_id, message, final_reply)
            if cur_ticket is not None:
                self.store.update_slots(session_id, last_ticket=cur_ticket)

        if not fallback_used and not pending_action and _is_cacheable_faq(message, history, effective_last):
            self.store.set_faq_cache(
                norm_q,
                {"reply": final_reply, "sources": sources, "search_queries": search_queries,
                 "tool_traces": traces, "mode": mode},
            )

        self.tracer.record(
            trace_id=trace_id, session_id=session_id, query=message, mode=mode,
            ttft_ms=ttft_ms or total_ms, total_ms=total_ms, tool_calls=traces, rag_hits=sources,
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
            fallback_used=fallback_used, error=err_msg,
        )
        yield {
            "type": "done",
            "trace_id": trace_id,
            "mode": mode,
            "sources": sources,
            "search_queries": search_queries,
            "tool_traces": traces,
            "pending_action": pending_action,
            "last_ticket": cur_ticket,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "ttft_ms": ttft_ms or total_ms,
            "elapsed_ms": total_ms,
        }
