"""持久化状态：本地队列（已从飞书长连接收下来的信）+ 游标 + 已发送幂等表 + 去重表。

一条契约义务 4 的落点在这里：

    「`next_cursor` 只在 legion 落库成功之后才算数」

所以这个 server 的**游标是本地队列里的序号（seq）**，不是飞书的任何 id。
长连接那边收一条就立刻落进这个文件里的队 —— legion 崩溃 / 重启拿同一个 cursor 重拉，
我们从队里再给同一批（幂等靠 `external_id`，那是 legion 那边去重的键）。

⚠️ 落盘是原子写（tmp + os.replace）：半截的文件不能变成「空状态」。
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

#: 队里最多留多少条没被 legion 取走的信。超了丢最旧的 —— 这很糟，所以留一个大数。
MAX_QUEUE = 1000

#: 用过即忘的 message_id 去重表留多长（飞书长连接断线重连可能重推同一条）。
MAX_SEEN = 2000

#: 一次 `mail_poll` 最多回多少条（截断时 `next_cursor` 是这批的末尾，不是最新）。
POLL_LIMIT = 50


def default_state_path() -> Path:
    env = os.environ.get("LEGION_MAIL_FEISHU_STATE")
    if env:
        return Path(env)
    return Path.home() / ".legion-mail-feishu" / "state.json"


class CursorError(ValueError):
    """cursor 不是这个 server 发出来的形状。"""


class State:
    """state.json 的内存镜像 + 原子落盘。

    锁只管内存与落盘 —— **网络调用绝不能在锁里**。
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_state_path()
        self._lock = threading.RLock()
        self.next_seq: int = 0
        self.queue: list[dict[str, Any]] = []
        self.sent: dict[str, dict[str, str]] = {}
        self.last_error: str | None = None
        self.seen: list[str] = []
        self._seen_set: set[str] = set()
        #: 长连接此刻活不活 —— **不落盘**（那是「这一刻」的事，不是事实记录）。
        self.connected: bool = False
        self._load()

    # ───────────────────────── 落盘 ─────────────────────────

    def _load(self) -> None:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        try:
            data = json.loads(raw)
        except ValueError:
            # 坏文件：不静默当空状态 —— 挪开留证，再当空状态起。
            broken = self.path.with_suffix(self.path.suffix + ".corrupt")
            try:
                os.replace(self.path, broken)
            except OSError:
                pass
            return
        self.next_seq = int(data.get("next_seq") or 0)
        self.queue = list(data.get("queue") or [])
        self.sent = dict(data.get("sent") or {})
        self.last_error = data.get("last_error")
        self.seen = [str(x) for x in (data.get("seen") or [])]
        self._seen_set = set(self.seen)

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "next_seq": self.next_seq,
            "queue": self.queue,
            "sent": self.sent,
            "last_error": self.last_error,
            "seen": self.seen,
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def save(self) -> None:
        with self._lock:
            self._save_locked()

    # ───────────────────────── 入站队 ─────────────────────────

    def append_item(self, item: dict[str, Any]) -> int:
        """把一条 InboundItem 放进队尾，返回它的 seq（从 1 开始）。"""
        with self._lock:
            self.next_seq += 1
            seq = self.next_seq
            self.queue.append({**item, "seq": seq})
            overflow = len(self.queue) - MAX_QUEUE
            if overflow > 0:
                del self.queue[:overflow]
                self.last_error = f"队列超过 {MAX_QUEUE} 条，丢了最旧的 {overflow} 条"
            self._save_locked()
            return seq

    def seen_message(self, message_id: str) -> bool:
        with self._lock:
            return message_id in self._seen_set

    def mark_seen(self, message_id: str) -> None:
        """记下一条已收的飞书 message_id（有上限，最旧的忘掉）。"""
        with self._lock:
            if message_id in self._seen_set:
                return
            self._seen_set.add(message_id)
            self.seen.append(message_id)
            overflow = len(self.seen) - MAX_SEEN
            if overflow > 0:
                for old in self.seen[:overflow]:
                    self._seen_set.discard(old)
                del self.seen[:overflow]
            self._save_locked()

    def poll(self, cursor: str, limit: int = POLL_LIMIT) -> dict[str, Any]:
        """`mail_poll` 的全部逻辑（纯内存 + 落盘，不碰网络）。

        - `cursor == ""` ⇒ 从队头开始（`Cursor::initial()`）。
        - 返回 `items`（去掉内部 `seq`）和 `next_cursor`。
        - 收到的 `cursor` 是 legion **已落库**的位置 ⇒ `seq <= cursor` 的可以清掉。
        """
        with self._lock:
            after = self._parse_cursor(cursor)
            pending = [it for it in self.queue if int(it["seq"]) > after]
            batch = pending[:limit]
            if batch:
                next_cursor = str(batch[-1]["seq"])
            else:
                next_cursor = cursor
            # 清掉 legion 已确认（已落库）的；留下的都是 > after 的
            if after > 0:
                self.queue = [it for it in self.queue if int(it["seq"]) > after]
                self._save_locked()
            items = [{k: v for k, v in it.items() if k != "seq"} for it in batch]
            return {"items": items, "next_cursor": next_cursor}

    def _parse_cursor(self, cursor: str) -> int:
        if cursor == "":
            return 0
        try:
            n = int(cursor)
        except (TypeError, ValueError):
            raise CursorError(f"cursor {cursor!r} 不是这个 server 发的（应该是十进制序号或空串）")
        if n < 0:
            raise CursorError(f"cursor {cursor!r} 是负数")
        return n

    # ───────────────────────── 出站幂等 ─────────────────────────

    def get_sent(self, message_id: str) -> dict[str, str] | None:
        with self._lock:
            hit = self.sent.get(message_id)
            return dict(hit) if hit else None

    def remember_sent(self, message_id: str, receipt: dict[str, str]) -> None:
        with self._lock:
            self.sent[message_id] = dict(receipt)
            # 幂等表不用无限长：留最近 2000 条
            if len(self.sent) > 2000:
                for key in list(self.sent.keys())[: len(self.sent) - 2000]:
                    del self.sent[key]
            self._save_locked()

    # ───────────────────────── 诊断 ─────────────────────────

    def set_last_error(self, err: str | None) -> None:
        with self._lock:
            if self.last_error == err:
                return
            self.last_error = err
            self._save_locked()

    def set_connected(self, connected: bool) -> None:
        with self._lock:
            self.connected = bool(connected)
