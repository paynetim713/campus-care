"""全链路可观测性 Tracing（SQLite 持久化 + 实时指标聚合）。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any


class Tracer:
    def __init__(self, db_path: Path | str | None = None) -> None:
        root = Path(__file__).resolve().parent
        path = Path(db_path) if db_path else (root / "data" / "traces.db")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = path
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS traces (
                    trace_id TEXT PRIMARY KEY,
                    created_at REAL NOT NULL,
                    session_id TEXT,
                    query TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    ttft_ms REAL,
                    total_ms REAL NOT NULL,
                    tool_calls_json TEXT,
                    rag_hits_json TEXT,
                    prompt_tokens INTEGER DEFAULT 0,
                    completion_tokens INTEGER DEFAULT 0,
                    fallback_used INTEGER DEFAULT 0,
                    cache_hit INTEGER DEFAULT 0,
                    error TEXT
                )
                """
            )
            conn.commit()

    @staticmethod
    def new_trace_id() -> str:
        return "tr_" + uuid.uuid4().hex[:12]

    def record(
        self,
        *,
        trace_id: str,
        session_id: str,
        query: str,
        mode: str,
        ttft_ms: float | None,
        total_ms: float,
        tool_calls: list[dict[str, Any]],
        rag_hits: list[dict[str, Any]],
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        fallback_used: bool = False,
        cache_hit: bool = False,
        error: str | None = None,
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO traces (
                    trace_id, created_at, session_id, query, mode,
                    ttft_ms, total_ms, tool_calls_json, rag_hits_json,
                    prompt_tokens, completion_tokens, fallback_used, cache_hit, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trace_id,
                    time.time(),
                    session_id,
                    query[:300],
                    mode,
                    round(ttft_ms, 1) if ttft_ms is not None else None,
                    round(total_ms, 1),
                    json.dumps(tool_calls, ensure_ascii=False),
                    json.dumps(rag_hits, ensure_ascii=False),
                    int(prompt_tokens),
                    int(completion_tokens),
                    1 if fallback_used else 0,
                    1 if cache_hit else 0,
                    error,
                ),
            )
            conn.commit()

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM traces ORDER BY created_at DESC LIMIT ?",
                (max(1, min(limit, 100)),),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["tool_calls"] = json.loads(d.pop("tool_calls_json") or "[]")
            d["rag_hits"] = json.loads(d.pop("rag_hits_json") or "[]")
            out.append(d)
        return out

    def metrics(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT ttft_ms, total_ms, prompt_tokens, completion_tokens, fallback_used, cache_hit FROM traces"
            ).fetchall()
        if not rows:
            return {
                "total_requests": 0,
                "avg_ttft_ms": 0.0,
                "p50_ms": 0.0,
                "p95_ms": 0.0,
                "fallback_rate": 0.0,
                "cache_hit_rate": 0.0,
                "total_tokens": 0,
            }
        totals = sorted(r["total_ms"] for r in rows)
        ttfts = [r["ttft_ms"] for r in rows if r["ttft_ms"] is not None]
        n = len(rows)

        def pct(arr: list[float], p: float) -> float:
            idx = min(len(arr) - 1, max(0, int(round((len(arr) - 1) * p))))
            return round(arr[idx], 1)

        return {
            "total_requests": n,
            "avg_ttft_ms": round(sum(ttfts) / len(ttfts), 1) if ttfts else 0.0,
            "p50_ms": pct(totals, 0.50),
            "p95_ms": pct(totals, 0.95),
            "fallback_rate": round(sum(r["fallback_used"] for r in rows) / n, 4),
            "cache_hit_rate": round(sum(r["cache_hit"] for r in rows) / n, 4),
            "total_tokens": sum((r["prompt_tokens"] or 0) + (r["completion_tokens"] or 0) for r in rows),
        }
