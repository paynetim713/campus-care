"""SQLite 工单仓储，字段和状态校验与 campus-care-backend 保持一致。"""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parent
DEFAULT_DB_PATH = ROOT / "data" / "campuscare.db"

LABELS = {"NEW": "新建", "IN_PROGRESS": "处理中", "DONE": "已完成"}
NOT_VISIBLE = "当前账号查不到这张工单，请核对编号。"
CATEGORIES = ("水电暖", "空调电器", "校园网络", "门窗五金", "课桌家具")

# 演示账号 -> requester_id（接入真实后端时由 X-Auth-Token 解析出用户身份）
OWNER_IDS = {"demo-a": 1, "demo-b": 2}
ID_OWNERS = {v: k for k, v in OWNER_IDS.items()}

# id, requester_id, building, floor, room, category, details, status, eta, technician_note, rating, rating_comment, created_at
SEED_ROWS = [
    (104, 1, "3栋", "4", "402", "空调电器", "宿舍空调不制冷且室内机漏水", "IN_PROGRESS", "今日下午",
     "已指派王师傅接单，初检为冷凝水管堵塞，预约今日下午上门处理。", None, None, "2026-12-18 14:20"),
    (108, 1, "3栋", "4", "402", "水电暖", "洗手间水龙头持续滴水", "DONE", None,
     "已免费更换老化阀芯并验收完工。", None, None, "2026-12-10 09:15"),
    (112, 1, "3栋", "4", "402", "门窗五金", "阳台推拉门门锁卡顿难以反锁", "NEW", None,
     None, None, None, "2026-12-20 19:05"),
    (209, 2, "5栋", "2", "201", "校园网络", "书桌物理网口无信号", "NEW", None,
     None, None, None, "2026-12-19 11:00"),
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS repair_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    requester_id INTEGER NOT NULL,
    building TEXT NOT NULL,
    floor TEXT NOT NULL,
    room TEXT NOT NULL,
    category TEXT NOT NULL,
    details TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'NEW',
    eta TEXT,
    technician_note TEXT,
    rating INTEGER,
    rating_comment TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_repairs_requester ON repair_requests(requester_id);
CREATE INDEX IF NOT EXISTS idx_repairs_status ON repair_requests(status);
"""

INSERT_SQL = (
    "INSERT OR REPLACE INTO repair_requests (id, requester_id, building, floor, room, category, details, "
    "status, eta, technician_note, rating, rating_comment, created_at, updated_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


class TicketError(ValueError):
    """业务规则校验失败，message 可直接展示给用户。"""


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


class TicketRepo:
    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._conn() as conn:
            conn.executescript(SCHEMA)
            if conn.execute("SELECT COUNT(*) FROM repair_requests").fetchone()[0] == 0:
                self._seed(conn)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _seed(conn: sqlite3.Connection) -> None:
        conn.executemany(INSERT_SQL, [row + (row[-1],) for row in SEED_ROWS])

    def reset_demo(self) -> None:
        with self._lock, self._conn() as conn:
            conn.execute("DELETE FROM repair_requests")
            conn.execute("DELETE FROM sqlite_sequence WHERE name = 'repair_requests'")
            self._seed(conn)

    @staticmethod
    def _to_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["owner"] = ID_OWNERS.get(d["requester_id"], f"user-{d['requester_id']}")
        return d

    def list_for_owner(self, owner: str) -> list[dict[str, Any]]:
        rid = OWNER_IDS.get(owner)
        if rid is None:
            return []
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM repair_requests WHERE requester_id = ? ORDER BY created_at DESC, id DESC",
                (rid,),
            ).fetchall()
        return [self._to_dict(r) for r in rows]

    def get(self, ticket_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM repair_requests WHERE id = ?", (ticket_id,)).fetchone()
        return self._to_dict(row) if row else None

    def _get_owned(self, conn: sqlite3.Connection, owner: str, ticket_id: int) -> sqlite3.Row:
        rid = OWNER_IDS.get(owner)
        row = conn.execute("SELECT * FROM repair_requests WHERE id = ?", (ticket_id,)).fetchone()
        if row is None or rid is None or row["requester_id"] != rid:
            raise TicketError(NOT_VISIBLE)
        return row

    def create(self, owner: str, building: str, floor: str, room: str, category: str, details: str) -> dict[str, Any]:
        rid = OWNER_IDS.get(owner)
        if rid is None:
            raise TicketError("当前账号无权提交报修。")
        values = {k: (v or "").strip() for k, v in
                  dict(building=building, floor=floor, room=room, category=category, details=details).items()}
        if not all(values.values()):
            raise TicketError("楼栋、楼层、房间、类别和问题描述均为必填项。")
        if values["category"] not in CATEGORIES:
            raise TicketError("故障类别需为：" + "、".join(CATEGORIES))
        if len(values["details"]) > 500:
            raise TicketError("问题描述不能超过 500 字。")
        now = _now()
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO repair_requests (requester_id, building, floor, room, category, details, status, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'NEW', ?, ?)",
                (rid, values["building"], values["floor"], values["room"], values["category"], values["details"], now, now),
            )
            row = conn.execute("SELECT * FROM repair_requests WHERE id = ?", (cur.lastrowid,)).fetchone()
        return self._to_dict(row)

    def rate(self, owner: str, ticket_id: int, stars: int, comment: str = "") -> dict[str, Any]:
        if not isinstance(stars, int) or not 1 <= stars <= 5:
            raise TicketError("评分需为 1 至 5 星。")
        with self._lock, self._conn() as conn:
            row = self._get_owned(conn, owner, ticket_id)
            if row["status"] != "DONE":
                raise TicketError(f"CC-{ticket_id} 当前状态为「{LABELS[row['status']]}」，只有已完成的工单才能评价。")
            if row["rating"] is not None:
                raise TicketError(f"CC-{ticket_id} 已评价过（{row['rating']} 星），对话通道不支持重复评价。")
            conn.execute(
                "UPDATE repair_requests SET rating = ?, rating_comment = ?, updated_at = ? WHERE id = ?",
                (stars, (comment or "").strip()[:300] or None, _now(), ticket_id),
            )
            row = conn.execute("SELECT * FROM repair_requests WHERE id = ?", (ticket_id,)).fetchone()
        return self._to_dict(row)

    def delete(self, owner: str, ticket_id: int) -> None:
        with self._lock, self._conn() as conn:
            row = self._get_owned(conn, owner, ticket_id)
            if row["status"] != "NEW":
                raise TicketError(
                    f"CC-{ticket_id} 当前状态为「{LABELS[row['status']]}」，师傅已接单处理，只有「新建」状态的工单可以撤销。"
                )
            conn.execute("DELETE FROM repair_requests WHERE id = ?", (ticket_id,))


_REPOS: dict[str, TicketRepo] = {}
_REPOS_LOCK = threading.Lock()


def get_repo() -> TicketRepo:
    """按 CAMPUSCARE_DB_PATH 返回仓储实例（测试与评测可指向独立数据库，互不污染演示数据）。"""
    path = os.getenv("CAMPUSCARE_DB_PATH", "").strip() or str(DEFAULT_DB_PATH)
    with _REPOS_LOCK:
        repo = _REPOS.get(path)
        if repo is None:
            repo = TicketRepo(path)
            _REPOS[path] = repo
        return repo
