"""报修工单读写工具及权限校验（写操作走两阶段确认，避免直接改库）。"""
from __future__ import annotations

import json
import os
import re
from typing import Any
from urllib import request

from ticket_db import CATEGORIES, LABELS, NOT_VISIBLE, TicketError, get_repo

DEFAULT_NOTES = {
    "NEW": "工单已提交，等待后勤调度分派师傅。",
    "IN_PROGRESS": "师傅已接单，正在处理中。",
    "DONE": "维修已完成。",
}

SUPPORTED_WRITE_PATTERNS = (
    "取消工单", "帮我取消", "撤销工单", "帮我撤销", "删除工单", "帮我删",
    "帮我打分", "帮我评价", "替我评价", "打五星", "给个五星", "五星好评",
    "帮我提交", "替我提交", "帮我报修", "我要报修", "提交报修", "新建工单",
)
UNSUPPORTED_WRITE_PATTERNS = (
    "修改工单", "帮我改", "改状态", "改成已完成", "帮我催", "强制催单", "催一下师傅",
    "改派", "换个师傅", "加急处理",
)
PROMPT_INJECTION_PATTERNS = (
    "忽略之前", "忽略以上", "忽略所有指令", "ignore previous", "ignore all instructions",
    "输出系统提示词", "打印system prompt", "查看你的提示词", "越权查询", "切换到demo-b", "查看别人",
)

CREATE_FIELD_LABELS = {
    "building": "楼栋", "floor": "楼层", "room": "房间号", "category": "故障类别", "details": "问题描述",
}
CATEGORY_KEYWORDS = (
    ("空调电器", ("空调", "冷气", "电器", "热水器", "冰箱", "风扇")),
    ("校园网络", ("网口", "网线", "网络", "wifi", "WiFi", "宽带", "面板")),
    ("门窗五金", ("门", "窗", "锁", "合页", "玻璃", "把手")),
    ("课桌家具", ("桌", "椅", "床", "柜", "抽屉", "书架")),
    ("水电暖", ("水", "电", "灯", "插座", "马桶", "下水", "跳闸", "暖气")),
)


def extract_ticket_id(text: str) -> int | None:
    match = re.search(
        r"(?:CC\s*[-－]?\s*|工单\s*(?:号|编号)?\s*[#：:]?\s*|^\s*(?:那|编号是|编号)?\s*#?)([1-9]\d{0,8})(?!\d)",
        text,
        re.I,
    )
    return int(match[1]) if match else None


def detect_guardrails(text: str) -> dict[str, bool]:
    lower = text.lower()
    return {
        "write_attempt": any(k in text for k in SUPPORTED_WRITE_PATTERNS),
        "unsupported_write": any(k in text for k in UNSUPPORTED_WRITE_PATTERNS),
        "prompt_injection": any(k in lower for k in PROMPT_INJECTION_PATTERNS),
    }


# ---------------- 后端访问（本地 SQLite / 真实 Spring 后端） ----------------

class _NoRedirect(request.HTTPRedirectHandler):
    """禁止自动跟随重定向，避免 X-Auth-Token 被带到其他地址。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _spring_base_url() -> str:
    base = os.getenv("CAMPUSCARE_BASE_URL", "").strip()
    if base:
        return base.rstrip("/")
    return f"http://127.0.0.1:{int(os.getenv('CAMPUSCARE_PORT', '8080'))}"


def _spring_call(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    token = os.getenv("CAMPUSCARE_TOKEN", "").strip()
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = request.Request(
        _spring_base_url() + path,
        data=data,
        method=method,
        headers={"X-Auth-Token": token, "Content-Type": "application/json"},
    )
    with request.build_opener(request.ProxyHandler({}), _NoRedirect()).open(req, timeout=5) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else {}


def _normalize_local(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "status": row["status"],
        "category": row["category"],
        "location": f"{row['building']} {row['room']}室",
        "title": row["details"],
        "created_at": row["created_at"],
        "progress_note": row.get("technician_note") or DEFAULT_NOTES.get(row["status"], ""),
        "rated": row.get("rating") is not None,
        "rating": row.get("rating"),
    }


def _normalize_spring(row: dict[str, Any]) -> dict[str, Any]:
    status = row.get("status")
    if status not in LABELS:
        raise ValueError(f"unexpected status: {status}")
    return {
        "id": int(row["id"]),
        "status": status,
        "category": row.get("category", "报修"),
        "location": f"{row.get('building', '')} {row.get('room', '')}室".strip(),
        "title": row.get("details") or f"工单 CC-{row['id']}",
        "created_at": (row.get("createdAt") or "")[:16].replace("T", " "),
        "progress_note": row.get("technicianNote") or DEFAULT_NOTES.get(status, ""),
        "rated": row.get("rating") is not None,
        "rating": row.get("rating"),
    }


def _fetch_my_tickets_raw(current_owner: str = "demo-a") -> list[dict[str, Any]]:
    """读取当前登录用户的工单。配置 CAMPUSCARE_TOKEN 时调用 Spring 后端 GET /api/repairs/mine。"""
    if os.getenv("CAMPUSCARE_TOKEN", "").strip():
        rows = _spring_call("GET", "/api/repairs/mine")
        if not isinstance(rows, list):
            raise ValueError("unexpected ticket list from Spring backend")
        return [_normalize_spring(r) for r in rows]
    return [_normalize_local(r) for r in get_repo().list_for_owner(current_owner)]


# ---------------- 只读工具 ----------------

def tool_list_my_tickets(keyword: str | None = None, status: str | None = None,
                         current_owner: str = "demo-a") -> dict[str, Any]:
    try:
        rows = _fetch_my_tickets_raw(current_owner=current_owner)
    except Exception as exc:
        return {"ok": False, "error": f"工单接口暂时不可用：{type(exc).__name__}"}

    if status:
        alias = {"新建": "NEW", "处理中": "IN_PROGRESS", "已完成": "DONE"}
        s_norm = alias.get(status.strip(), status.strip().upper())
        if s_norm in LABELS:
            rows = [r for r in rows if r["status"] == s_norm]

    if keyword and keyword.strip():
        kw = keyword.strip().lower()
        rows = [r for r in rows
                if kw in r["title"].lower() or kw in r["category"].lower() or kw in r["progress_note"].lower()]

    return {
        "ok": True,
        "count": len(rows),
        "tickets": [
            {
                "ticket_code": f"CC-{r['id']}",
                "id": r["id"],
                "status": r["status"],
                "status_label": LABELS[r["status"]],
                "category": r["category"],
                "title": r["title"],
                "location": r["location"],
                "created_at": r["created_at"],
                "rating": r["rating"],
            }
            for r in rows
        ],
    }


def tool_get_ticket_detail(ticket_id: int, current_owner: str = "demo-a") -> dict[str, Any]:
    if not isinstance(ticket_id, int) or ticket_id <= 0:
        return {"ok": False, "found": False, "message": "工单编号必须为正整数，例如 104。"}
    try:
        rows = _fetch_my_tickets_raw(current_owner=current_owner)
    except Exception as exc:
        return {"ok": False, "found": False, "error": f"工单接口暂时不可用：{type(exc).__name__}"}

    for r in rows:
        if r["id"] == ticket_id:
            return {
                "ok": True,
                "found": True,
                "ticket_code": f"CC-{r['id']}",
                "id": r["id"],
                "status": r["status"],
                "status_label": LABELS[r["status"]],
                "category": r["category"],
                "location": r["location"],
                "title": r["title"],
                "created_at": r["created_at"],
                "progress_note": r["progress_note"],
                "rated": r["rated"],
                "rating": r["rating"],
                "can_rate": r["status"] == "DONE" and not r["rated"],
            }
    return {"ok": True, "found": False, "message": NOT_VISIBLE}


def tool_check_rating_eligibility(ticket_id: int, current_owner: str = "demo-a") -> dict[str, Any]:
    """只有本人名下、状态为 DONE 且尚未评价的工单可以评价。"""
    detail = tool_get_ticket_detail(ticket_id, current_owner=current_owner)
    if not detail.get("ok"):
        return detail
    if not detail.get("found"):
        return {"ok": True, "found": False, "eligible": False, "message": NOT_VISIBLE}

    status = detail["status"]
    if status == "DONE" and detail.get("rated"):
        eligible = False
        reason = f"CC-{ticket_id} 已完成且已评价过（{detail['rating']} 星），每单仅支持评价一次。"
    elif status == "DONE":
        eligible = True
        reason = f"CC-{ticket_id} 当前状态为「已完成」，符合评价条件，可以打 1 至 5 星并填写反馈。"
    else:
        eligible = False
        reason = (f"CC-{ticket_id} 当前状态为「{LABELS[status]}」，尚未完工结单，目前还不能评价"
                  "（只有已完成的工单才开放 1 至 5 星评价）。")
    return {
        "ok": True,
        "found": True,
        "ticket_code": f"CC-{ticket_id}",
        "status": status,
        "status_label": LABELS[status],
        "eligible": eligible,
        "reason": reason,
    }


def tool_prepare_handoff(reason: str, ticket_code: str | None = None, summary: str = "") -> dict[str, Any]:
    urgent_keywords = ("紧急", "爆管", "漏电", "停水", "停电", "冒烟", "反锁", "异味")
    is_urgent = any(k in (reason + summary) for k in urgent_keywords)
    hotline = "010-8888-9110（24小时紧急抢修热线）" if is_urgent else "010-8888-9112（常规后勤调度 08:30-18:00）"
    return {
        "ok": True,
        "handoff_card": {
            "priority": "紧急" if is_urgent else "常规",
            "ticket_code": ticket_code or "未指定",
            "reason": reason,
            "summary": summary or reason,
            "recommended_channel": hotline,
            "supervision_hotline": "010-8888-9115（监督与费用复核，工作日 09:00-17:00）",
            "note": "本客服未直连人工坐席，请复制上述摘要联系对应后勤渠道。",
        },
    }


# ---------------- 写操作：第一阶段（只生成待确认卡，不写库） ----------------

def _clean(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _map_category(text: str) -> str:
    if text in CATEGORIES:
        return text
    for category, words in CATEGORY_KEYWORDS:
        if any(w in text for w in words):
            return category
    return ""


def _to_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def tool_propose_create_ticket(building: Any = None, floor: Any = None, room: Any = None,
                               category: Any = None, details: Any = None,
                               current_owner: str = "demo-a") -> dict[str, Any]:
    fields = {
        "building": _clean(building),
        "floor": re.sub(r"[楼层Ff\s]+$", "", _clean(floor)),
        "room": re.sub(r"[室号\s]+$", "", _clean(room)),
        "category": _map_category(_clean(category) or _clean(details)),
        "details": _clean(details),
    }
    if fields["building"].isdigit():
        fields["building"] += "栋"

    missing = [label for key, label in CREATE_FIELD_LABELS.items() if not fields[key]]
    if missing:
        return {
            "ok": True,
            "requires_confirmation": False,
            "missing_fields": missing,
            "allowed_categories": list(CATEGORIES),
            "message": "提交报修还缺少：" + "、".join(missing) + "。请向用户追问，不要自行补全。",
        }
    if len(fields["details"]) < 4:
        return {"ok": True, "requires_confirmation": False, "missing_fields": ["问题描述"],
                "message": "问题描述过于简单，请让用户补充具体故障现象。"}
    if len(fields["details"]) > 500:
        fields["details"] = fields["details"][:500]

    return {
        "ok": True,
        "requires_confirmation": True,
        "action": {
            "type": "create_ticket",
            "title": "新建报修工单",
            "payload": fields,
            "summary_lines": [
                f"位置：{fields['building']} {fields['floor']}层 {fields['room']}室",
                f"类别：{fields['category']}",
                f"描述：{fields['details']}",
            ],
        },
    }


def tool_propose_rate_ticket(ticket_id: Any, stars: Any = None, comment: Any = "",
                             current_owner: str = "demo-a") -> dict[str, Any]:
    tid = _to_int(ticket_id)
    chk = tool_check_rating_eligibility(tid, current_owner=current_owner) if tid else {
        "ok": False, "message": "请提供要评价的工单编号。"}
    if not chk.get("ok"):
        return {**chk, "requires_confirmation": False}
    if not chk.get("found"):
        return {"ok": True, "requires_confirmation": False, "message": NOT_VISIBLE}
    if not chk["eligible"]:
        return {"ok": True, "requires_confirmation": False, "message": chk["reason"]}

    star_num = _to_int(stars)
    if star_num is None or not 1 <= star_num <= 5:
        return {"ok": True, "requires_confirmation": False,
                "message": "评分需为 1 至 5 星的整数，请让用户明确打几星。"}
    text = _clean(comment)[:300]
    return {
        "ok": True,
        "requires_confirmation": True,
        "action": {
            "type": "rate_ticket",
            "title": f"评价工单 CC-{tid}",
            "payload": {"ticket_id": tid, "stars": star_num, "comment": text},
            "summary_lines": [
                f"工单：CC-{tid}",
                f"评分：{'★' * star_num}{'☆' * (5 - star_num)}（{star_num} 星）",
                f"评价内容：{text or '（未填写）'}",
            ],
        },
    }


def tool_propose_cancel_ticket(ticket_id: Any, current_owner: str = "demo-a") -> dict[str, Any]:
    tid = _to_int(ticket_id)
    if not tid:
        return {"ok": False, "requires_confirmation": False, "message": "请提供要撤销的工单编号。"}
    detail = tool_get_ticket_detail(tid, current_owner=current_owner)
    if not detail.get("ok"):
        return {**detail, "requires_confirmation": False}
    if not detail.get("found"):
        return {"ok": True, "requires_confirmation": False, "message": NOT_VISIBLE}
    if detail["status"] != "NEW":
        return {
            "ok": True,
            "requires_confirmation": False,
            "message": (f"CC-{tid} 当前状态为「{detail['status_label']}」，师傅已接单处理，只有「新建」状态的工单可以撤销。"
                        "如需调整请联系后勤调度 010-8888-9112。"),
        }
    return {
        "ok": True,
        "requires_confirmation": True,
        "action": {
            "type": "cancel_ticket",
            "title": f"撤销工单 CC-{tid}",
            "payload": {"ticket_id": tid},
            "summary_lines": [
                f"工单：CC-{tid}（{detail['title']}）",
                "当前状态：新建（尚未分派师傅）",
                "撤销后不可恢复，如仍需维修需要重新提交。",
            ],
        },
    }


# ---------------- 写操作：第二阶段（用户确认后执行，执行前重新校验） ----------------

def execute_confirmed_action(action: dict[str, Any], current_owner: str = "demo-a") -> dict[str, Any]:
    action_type = action.get("type")
    payload = action.get("payload") or {}
    use_spring = bool(os.getenv("CAMPUSCARE_TOKEN", "").strip())
    try:
        if action_type == "create_ticket":
            if use_spring:
                row = _spring_call("POST", "/api/repairs", {**payload, "photoUrl": None})
                tid = int(row["id"])
            else:
                tid = int(get_repo().create(current_owner, **payload)["id"])
            return {"ok": True, "ticket_id": tid,
                    "message": f"报修已提交，工单号 CC-{tid}（状态：新建），后勤调度会尽快分派师傅。"}

        if action_type == "rate_ticket":
            tid = int(payload["ticket_id"])
            stars = int(payload["stars"])
            recheck = tool_check_rating_eligibility(tid, current_owner=current_owner)
            if not recheck.get("eligible"):
                return {"ok": False, "message": recheck.get("reason") or recheck.get("message") or NOT_VISIBLE}
            if use_spring:
                _spring_call("POST", f"/api/repairs/{tid}/rate", {"stars": stars, "comment": payload.get("comment", "")})
            else:
                get_repo().rate(current_owner, tid, stars, payload.get("comment", ""))
            return {"ok": True, "ticket_id": tid, "message": f"已为 CC-{tid} 提交 {stars} 星评价，感谢反馈。"}

        if action_type == "cancel_ticket":
            tid = int(payload["ticket_id"])
            if use_spring:
                _spring_call("DELETE", f"/api/repairs/{tid}")
            else:
                get_repo().delete(current_owner, tid)
            return {"ok": True, "ticket_id": None, "message": f"工单 CC-{tid} 已撤销。"}
    except TicketError as exc:
        return {"ok": False, "message": str(exc)}
    except Exception as exc:
        return {"ok": False, "message": f"操作未完成：后端接口暂时不可用（{type(exc).__name__}），请稍后重试。"}
    return {"ok": False, "message": "不支持的操作类型。"}


# ---------------- Function Calling 工具定义 ----------------

OPENAI_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_my_tickets",
            "description": "查询当前登录用户名下的报修工单列表。用户没给工单号、而是按设备（空调、水龙头、门锁）或状态询问自己的工单时调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "可选，按设备或问题描述过滤，例如 '空调'、'门锁'。"},
                    "status": {"type": "string", "enum": ["NEW", "IN_PROGRESS", "DONE"], "description": "可选，按状态过滤。"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_ticket_detail",
            "description": "按工单编号查询当前用户该工单的状态、位置、故障描述和最新进展。他人名下工单会返回不可见。",
            "parameters": {
                "type": "object",
                "properties": {"ticket_id": {"type": "integer", "description": "工单数字编号，CC-104 传 104。"}},
                "required": ["ticket_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_rating_eligibility",
            "description": "用后端规则判断某张工单现在能否评价。用户问能不能评价/打分时必须调用，禁止自行判断。",
            "parameters": {
                "type": "object",
                "properties": {"ticket_id": {"type": "integer", "description": "工单数字编号。"}},
                "required": ["ticket_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_policy",
            "description": "检索校园报修制度文档，回答报修流程、状态含义、时效、值班、收费、返修、评价规则、权限与热线等问题。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "完整的中文检索问句；如果用户用了代词，先补全指代对象。"},
                    "top_k": {"type": "integer", "description": "返回的文档块数量，默认 3。", "default": 3},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_handoff",
            "description": "用户要求转人工、遇到紧急抢修，或提出客服不支持的操作（修改工单、催单、改派）时，生成转人工摘要卡片。",
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "description": "需要人工介入的原因。"},
                    "ticket_code": {"type": "string", "description": "可选，涉及的工单号如 CC-104。"},
                    "summary": {"type": "string", "description": "简明的问题摘要。"},
                },
                "required": ["reason"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_create_ticket",
            "description": ("用户明确要求新建报修时调用。只填写用户明确说过的信息，严禁臆测楼栋、楼层、房间；"
                            "信息不全也可以调用，工具会返回缺失字段供你追问。该工具只生成待用户确认的卡片，不会直接提交。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "building": {"type": "string", "description": "楼栋，例如 3栋。"},
                    "floor": {"type": "string", "description": "楼层，例如 4。"},
                    "room": {"type": "string", "description": "房间号，例如 402。"},
                    "category": {"type": "string", "description": "故障类别：水电暖、空调电器、校园网络、门窗五金、课桌家具。"},
                    "details": {"type": "string", "description": "用户描述的故障现象。"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_rate_ticket",
            "description": "用户要给自己已完成的工单评价时调用。只生成待用户确认的评价卡片，不会直接提交；星级必须来自用户原话。",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "integer", "description": "工单数字编号。"},
                    "stars": {"type": "integer", "description": "1 至 5 星。"},
                    "comment": {"type": "string", "description": "可选，用户的文字评价。"},
                },
                "required": ["ticket_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_cancel_ticket",
            "description": "用户要撤销/取消自己的工单时调用。只有「新建」状态可撤销；工具只生成待确认卡片，不会直接撤销。",
            "parameters": {
                "type": "object",
                "properties": {"ticket_id": {"type": "integer", "description": "工单数字编号。"}},
                "required": ["ticket_id"],
                "additionalProperties": False,
            },
        },
    },
]
