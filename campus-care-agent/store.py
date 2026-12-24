"""会话记忆、滑动窗口限流与热点缓存（支持 Redis，本地无 Redis 时自动降级为内存版）。
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from collections import deque
from typing import Any

try:
    import redis  # type: ignore
except ImportError:  # pragma: no cover
    redis = None


class SessionStore:
    """统一封装：多轮对话历史、实体槽位(last_ticket)、滑动窗口限流、通用 FAQ 缓存。"""

    def __init__(
        self,
        redis_url: str | None = None,
        window_turns: int = 6,
        session_ttl_sec: int = 3600,
        rate_limit_max: int = 20,
        rate_limit_window_sec: int = 60,
        cache_ttl_sec: int = 300,
    ) -> None:
        self.window_turns = window_turns
        self.session_ttl_sec = session_ttl_sec
        self.rate_limit_max = rate_limit_max
        self.rate_limit_window_sec = rate_limit_window_sec
        self.cache_ttl_sec = cache_ttl_sec

        self._lock = threading.Lock()
        self._mem_history: dict[str, tuple[float, list[dict[str, str]]]] = {}
        self._mem_slots: dict[str, tuple[float, dict[str, Any]]] = {}
        self._mem_rate: dict[str, deque[float]] = {}
        self._mem_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._mem_actions: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        self._mem_budget: dict[str, int] = {}

        self._redis = None
        self.backend = "memory"
        url = (redis_url if redis_url is not None else os.getenv("REDIS_URL", "")).strip()
        if url and redis is not None:
            try:
                client = redis.from_url(url, decode_responses=True, socket_connect_timeout=1.5)
                client.ping()
                self._redis = client
                self.backend = "redis"
            except Exception:
                self._redis = None
                self.backend = "memory (redis fallback)"

    # ---------- 1. 滑动窗口限流（Redis ZSET / 内存 deque） ----------
    def allow_request(self, client_key: str, limit: int | None = None) -> tuple[bool, int]:
        """返回 (是否放行, 窗口内当前请求次数)。limit 为空时使用默认上限。"""
        limit = limit or self.rate_limit_max
        now = time.time()
        window_start = now - self.rate_limit_window_sec

        if self._redis is not None:
            key = f"cc:rate:{client_key}"
            member = f"{now:.6f}:{uuid.uuid4().hex[:8]}"
            pipe = self._redis.pipeline()
            pipe.zremrangebyscore(key, 0, window_start)
            pipe.zcard(key)
            _, count = pipe.execute()
            if count >= limit:
                return False, int(count)
            pipe = self._redis.pipeline()
            pipe.zadd(key, {member: now})
            pipe.expire(key, self.rate_limit_window_sec + 5)
            pipe.execute()
            return True, int(count) + 1

        with self._lock:
            q = self._mem_rate.setdefault(client_key, deque())
            while q and q[0] < window_start:
                q.popleft()
            if len(q) >= limit:
                return False, len(q)
            q.append(now)
            return True, len(q)

    # ---------- 2. 多轮对话记忆（滑动窗口，只保留最近 N 轮） ----------
    def get_history(self, session_id: str) -> list[dict[str, str]]:
        if not session_id:
            return []
        if self._redis is not None:
            raw = self._redis.lrange(f"cc:hist:{session_id}", 0, -1)
            return [json.loads(item) for item in raw]

        with self._lock:
            entry = self._mem_history.get(session_id)
            if not entry:
                return []
            expires_at, items = entry
            if time.time() > expires_at:
                self._mem_history.pop(session_id, None)
                return []
            return list(items)

    def append_turn(self, session_id: str, user_msg: str, assistant_msg: str) -> None:
        if not session_id:
            return
        max_msgs = self.window_turns * 2
        pair = [
            {"role": "user", "content": user_msg},
            {"role": "assistant", "content": assistant_msg},
        ]
        if self._redis is not None:
            key = f"cc:hist:{session_id}"
            pipe = self._redis.pipeline()
            for item in pair:
                pipe.rpush(key, json.dumps(item, ensure_ascii=False))
            pipe.ltrim(key, -max_msgs, -1)
            pipe.expire(key, self.session_ttl_sec)
            pipe.execute()
            return

        with self._lock:
            _, items = self._mem_history.get(session_id, (0.0, []))
            items = (items + pair)[-max_msgs:]
            self._mem_history[session_id] = (time.time() + self.session_ttl_sec, items)

    # ---------- 3. 实体槽位记忆（如 last_ticket） ----------
    def get_slots(self, session_id: str) -> dict[str, Any]:
        if not session_id:
            return {}
        if self._redis is not None:
            raw = self._redis.get(f"cc:slots:{session_id}")
            return json.loads(raw) if raw else {}

        with self._lock:
            entry = self._mem_slots.get(session_id)
            if not entry:
                return {}
            expires_at, slots = entry
            if time.time() > expires_at:
                self._mem_slots.pop(session_id, None)
                return {}
            return dict(slots)

    def update_slots(self, session_id: str, **updates: Any) -> dict[str, Any]:
        if not session_id:
            return updates
        slots = self.get_slots(session_id)
        for k, v in updates.items():
            if v is not None:
                slots[k] = v
        if self._redis is not None:
            self._redis.setex(
                f"cc:slots:{session_id}",
                self.session_ttl_sec,
                json.dumps(slots, ensure_ascii=False),
            )
            return slots

        with self._lock:
            self._mem_slots[session_id] = (time.time() + self.session_ttl_sec, slots)
            return dict(slots)

    def clear_session(self, session_id: str) -> None:
        if not session_id:
            return
        if self._redis is not None:
            self._redis.delete(f"cc:hist:{session_id}", f"cc:slots:{session_id}")
            return
        with self._lock:
            self._mem_history.pop(session_id, None)
            self._mem_slots.pop(session_id, None)

    # ---------- 4. 通用规则 FAQ 热点缓存（严禁缓存个人工单数据！） ----------
    def get_faq_cache(self, normalized_query: str) -> dict[str, Any] | None:
        if self._redis is not None:
            raw = self._redis.get(f"cc:faq:{normalized_query}")
            return json.loads(raw) if raw else None

        with self._lock:
            entry = self._mem_cache.get(normalized_query)
            if not entry:
                return None
            expires_at, data = entry
            if time.time() > expires_at:
                self._mem_cache.pop(normalized_query, None)
                return None
            return dict(data)

    def set_faq_cache(self, normalized_query: str, payload: dict[str, Any]) -> None:
        if self._redis is not None:
            self._redis.setex(
                f"cc:faq:{normalized_query}",
                self.cache_ttl_sec,
                json.dumps(payload, ensure_ascii=False),
            )
            return
        with self._lock:
            self._mem_cache[normalized_query] = (time.time() + self.cache_ttl_sec, dict(payload))

    def clear_faq_cache(self) -> None:
        """知识库更新后主动失效 FAQ 缓存，避免返回旧规定。"""
        if self._redis is not None:
            for key in self._redis.scan_iter("cc:faq:*"):
                self._redis.delete(key)
            return
        with self._lock:
            self._mem_cache.clear()

    # ---------- 5. 待确认写操作（单次有效 + 过期时间） ----------
    def save_pending_action(self, session_id: str, action: dict[str, Any], ttl_sec: int = 600) -> None:
        action_id = action["action_id"]
        if self._redis is not None:
            self._redis.setex(f"cc:act:{session_id}:{action_id}", ttl_sec, json.dumps(action, ensure_ascii=False))
            return
        with self._lock:
            self._mem_actions[(session_id, action_id)] = (time.time() + ttl_sec, dict(action))

    def pop_pending_action(self, session_id: str, action_id: str) -> dict[str, Any] | None:
        """取出并删除待确认操作：同一张确认卡只能执行一次，防止重复提交。"""
        if self._redis is not None:
            key = f"cc:act:{session_id}:{action_id}"
            pipe = self._redis.pipeline()  # MULTI/EXEC 事务，GET 与 DELETE 原子执行
            pipe.get(key)
            pipe.delete(key)
            raw, _ = pipe.execute()
            return json.loads(raw) if raw else None
        with self._lock:
            entry = self._mem_actions.pop((session_id, action_id), None)
        if not entry or time.time() > entry[0]:
            return None
        return entry[1]

    # ---------- 6. 每日全局 Token 预算（公网部署防止额度被刷光） ----------
    def add_tokens(self, n: int) -> None:
        if n <= 0:
            return
        day = time.strftime("%Y%m%d")
        if self._redis is not None:
            pipe = self._redis.pipeline()
            pipe.incrby(f"cc:budget:{day}", int(n))
            pipe.expire(f"cc:budget:{day}", 172800)
            pipe.execute()
            return
        with self._lock:
            self._mem_budget[day] = self._mem_budget.get(day, 0) + int(n)

    def tokens_used_today(self) -> int:
        day = time.strftime("%Y%m%d")
        if self._redis is not None:
            return int(self._redis.get(f"cc:budget:{day}") or 0)
        with self._lock:
            return self._mem_budget.get(day, 0)
