"""收进站：飞书长连接（`lark_oapi.ws.Client`）收到 `im.message.receive_v1` → InboundItem → 落本地队。

为什么要「后台线程 + 本地队」而不是在 `mail_poll` 里现拉 —— 跟 `legion-mail-telegram` 同一条口径：

- 契约的时延约束：`mail_poll` **不许长轮询阻塞**（`tools/call` 上限 120s，而 legion 那边
  的 ingress 线程只有一条 —— 卡住就整条通道停摆）。所以 `mail_poll` 只从队里拿。
- 推送型通道的「推」由 server 进程自己收：飞书是 WebSocket 长连接。
- 落盘队列 + legion 的游标（本地 seq）解出契约义务 4：legion 崩溃后拿同一个 cursor
  重拉，我们还能给同一批。

⚠️ 长连接那层的 SDK 只做协议（鉴权、心跳、重连、分片）；**事件 JSON 到 InboundItem
的映射全在我们手里**（`FeishuEventSink._do_without_validation` 直接读 dict，不走 SDK 的
类型模型）—— 少一层映射，也好测。
"""

from __future__ import annotations

import base64
import json
import mimetypes
import threading
from datetime import UTC, datetime
from typing import Any

from .feishu import FeishuClient, FeishuError
from .store import State

#: 契约：单条 item 的附件总字节 ≤ 4 MiB（**base64 之后**）—— 超了走 unavailable。
MAX_ATTACHMENT_B64_TOTAL = 4 * 1024 * 1024


def _b64_len(n: int) -> int:
    return ((n + 2) // 3) * 4


def rfc3339_from_ms(ms: Any) -> str:
    """飞书的 `create_time` 是**毫秒**的字符串 → RFC3339（UTC）。"""
    try:
        secs = int(str(ms)) / 1000.0
    except (TypeError, ValueError):
        secs = 0.0
    return datetime.fromtimestamp(secs, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_content(raw: Any) -> dict[str, Any]:
    """飞书消息的 `content` 是一段 JSON 字符串 —— 解成 dict；解不开当空。"""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


# ───────────────────────── 文本 ─────────────────────────


def _replace_mentions(text: str, mentions: list[dict[str, Any]]) -> str:
    """text 里的 `@_user_1` 占位符换回 `@名字`（飞书在正文里就放这个占位符）。"""
    for m in mentions:
        key = m.get("key")
        if not key:
            continue
        name = m.get("name") or ""
        text = text.replace(str(key), f"@{name}" if name else str(key))
    return text


def _flatten_post(content: dict[str, Any]) -> str:
    """富文本 post → 纯文本（按行拼）。兼容带 locale 外壳（zh_cn/en_us）的两种形状。"""
    body = content
    if "content" not in body and "title" not in body:
        for key in ("zh_cn", "en_us", "ja_jp"):
            inner = content.get(key)
            if isinstance(inner, dict):
                body = inner
                break
    lines: list[str] = []
    title = body.get("title")
    if isinstance(title, str) and title.strip():
        lines.append(title)
    rows = body.get("content")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, list):
                continue
            parts: list[str] = []
            for elem in row:
                if not isinstance(elem, dict):
                    continue
                tag = elem.get("tag")
                if tag == "text":
                    parts.append(str(elem.get("text") or ""))
                elif tag == "at":
                    parts.append("@" + str(elem.get("user_name") or elem.get("user_id") or ""))
                elif tag == "a":
                    parts.append(str(elem.get("text") or elem.get("href") or ""))
                elif tag == "emoji":
                    parts.append(f"[{elem.get('emoji_type') or 'emoji'}]")
                elif tag == "code_block":
                    parts.append(str(elem.get("text") or ""))
                # img / media / hr：正文里没有文字，附件另有路
            lines.append("".join(parts))
    return "\n".join(lines).strip()


def extract_text(message_type: str, content: dict[str, Any], mentions: list[dict[str, Any]]) -> str:
    if message_type == "text":
        return _replace_mentions(str(content.get("text") or ""), mentions)
    if message_type == "post":
        return _flatten_post(content)
    return ""


# ───────────────────────── 附件 ─────────────────────────


def _media_sources(message_type: str, content: dict[str, Any]) -> list[dict[str, Any]]:
    """一条消息里带的资源（`resource_type` 是飞书下载接口的 `type` 参数）。"""
    out: list[dict[str, Any]] = []
    if message_type == "image":
        key = content.get("image_key")
        if key:
            out.append({"file_key": str(key), "resource_type": "image", "filename": None})
    elif message_type == "file":
        key = content.get("file_key")
        if key:
            out.append({"file_key": str(key), "resource_type": "file", "filename": content.get("file_name")})
    elif message_type == "audio":
        key = content.get("file_key")
        if key:
            out.append({"file_key": str(key), "resource_type": "file", "filename": "audio"})
    elif message_type == "media":
        key = content.get("file_key")
        if key:
            out.append({"file_key": str(key), "resource_type": "file", "filename": content.get("file_name")})
    elif message_type == "sticker":
        key = content.get("file_key")
        if key:
            out.append({"file_key": str(key), "resource_type": "file", "filename": "sticker"})
    return out


def _unavailable(
    file_key: str,
    reason: str,
    *,
    filename: str | None,
    mime: str | None,
) -> dict[str, Any]:
    return {
        "external_ref": file_key,
        "bytes": {"kind": "unavailable", "reason": reason, "upstream": {"file_key": file_key}},
        "filename": filename,
        "mime": mime,
        "transcript": None,
    }


def _collect_attachments(
    message_id: str,
    message_type: str,
    content: dict[str, Any],
    client: FeishuClient | None,
) -> list[dict[str, Any]]:
    """把消息里的资源逐个换出字节（poll 那一刻换 —— 飞书的 file_key 会过期）。

    失败 / 超限 ⇒ `unavailable`，**不整批失败、不静默丢**。
    """
    out: list[dict[str, Any]] = []
    budget = MAX_ATTACHMENT_B64_TOTAL

    for src in _media_sources(message_type, content):
        file_key = src["file_key"]
        filename = src.get("filename")
        mime = mimetypes.guess_type(filename)[0] if filename else None

        if client is None:
            out.append(_unavailable(file_key, "没装飞书客户端（离线建 item）", filename=filename, mime=mime))
            continue

        try:
            data, ctype = client.download_resource(message_id, file_key, resource_type=src["resource_type"])
        except FeishuError as e:
            out.append(_unavailable(file_key, f"拿不到资源：{e.detail}", filename=filename, mime=mime))
            continue

        b64 = base64.b64encode(data).decode("ascii")
        if len(b64) > budget:
            out.append(
                _unavailable(
                    file_key,
                    f"附件太大：{len(data)} 字节（base64 后 {len(b64)} > 4 MiB 上限）",
                    filename=filename,
                    mime=mime,
                )
            )
            continue
        budget -= len(b64)
        out.append(
            {
                "external_ref": file_key,
                "bytes": {"kind": "base64", "data": b64},
                "filename": filename,
                "mime": ctype or mime,
                "transcript": None,
            }
        )
    return out


# ───────────────────────── 事件 → item ─────────────────────────


def build_item(event: dict[str, Any], client: FeishuClient | None) -> dict[str, Any] | None:
    """`im.message.receive_v1` 的 `event` → 契约里的 `InboundItem`；缺字段 ⇒ `None`。"""
    message = event.get("message")
    if not isinstance(message, dict):
        return None
    message_id = message.get("message_id")
    chat_id = message.get("chat_id")
    if not message_id or not chat_id:
        return None

    message_type = str(message.get("message_type") or "")
    content = parse_content(message.get("content"))
    mentions = message.get("mentions")
    mentions_list = mentions if isinstance(mentions, list) else []

    text = extract_text(message_type, content, mentions_list)
    attachments = _collect_attachments(str(message_id), message_type, content, client)

    return {
        # 上游稳定 id：同一条消息重投时不变（飞书 message_id 是 om_ 开头的全局唯一值）
        "external_id": f"fs:{chat_id}:{message_id}",
        # 地址的 local 部分是**会话**（chat_id）：群里说话回到群里，单聊回到单聊
        "from": f"{chat_id}@feishu.local",
        "from_name": None,  # 飞书事件里没有发送者名字（要 contact 权限另查）
        "subject": "",
        "text": text,
        "timestamp": rfc3339_from_ms(message.get("create_time")),
        "reply_to": message.get("parent_id") or None,
        "attachments": attachments,
        "raw": message,
    }


class FeishuEventSink:
    """lark_oapi 长连接客户端认的 `event_handler`（duck-typed）。

    SDK 在 `_handle_data_frame` 里调 `self._event_handler._do_without_validation(payload)`，
    传的是整段事件 JSON 的字节。我们直接读 dict —— 不走 SDK 的类型模型。
    """

    def __init__(self, client: FeishuClient | None, state: State, *, logger: Any = None) -> None:
        self.client = client
        self.state = state
        self._logger = logger

    def _log(self, msg: str) -> None:
        if self._logger is not None:
            self._logger(msg)

    # ───── 长连接状态（`build_ws_client` 的钩子调） ─────

    def mark_connected(self) -> None:
        self.state.set_connected(True)
        self.state.set_last_error(None)

    def mark_disconnected(self) -> None:
        self.state.set_connected(False)

    # ───── SDK 回调 ─────

    def _do_without_validation(self, payload: bytes) -> None:
        try:
            data = json.loads(payload.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            self.state.set_last_error(f"长连接收了一包读不了的 JSON：{e!r}")
            return None
        if isinstance(data, dict):
            self.ingest_event(data)
        return None

    def ingest_event(self, data: dict[str, Any]) -> None:
        """一整段事件（header + event）→ 必要时落队并记去重。"""
        header = data.get("header") or {}
        if header.get("event_type") != "im.message.receive_v1":
            return
        event = data.get("event") or {}
        message = event.get("message") or {}
        message_id = message.get("message_id") if isinstance(message, dict) else None
        if not message_id:
            return
        if self.state.seen_message(str(message_id)):
            return
        try:
            item = build_item(event, self.client)
        except Exception as e:  # noqa: BLE001 - 一条坏事件不能卡死后面
            self.state.set_last_error(f"build_item 失败：{e!r}")
            return
        if item is not None:
            self.state.append_item(item)
        self.state.mark_seen(str(message_id))
        self.state.set_last_error(None)


def build_ws_client(app_id: str, app_secret: str, sink: FeishuEventSink) -> Any:
    """构造 lark_oapi 的长连接客户端 —— 唯一碰 SDK 的地方。

    `_TrackedWS._connect` 是**第一次连上**的钩子：SDK 的 `on_reconnected` 只在重连时响，
    第一次连上不响；而「此刻能不能收」要如实报给 `mail_status`。
    """
    from lark_oapi.core.enum import LogLevel
    from lark_oapi.ws import Client as WSClient

    class _TrackedWS(WSClient):
        async def _connect(self) -> None:
            await super()._connect()
            if self._conn is not None:
                sink.mark_connected()

    ws = _TrackedWS(
        app_id,
        app_secret,
        log_level=LogLevel.WARNING,
        event_handler=sink,
        auto_reconnect=True,
    )
    ws.on_reconnecting = sink.mark_disconnected
    ws.on_reconnected = sink.mark_connected
    return ws


class Poller(threading.Thread):
    """后台长连接线程。只负责收进本地队 —— 不碰 `mail_poll` 那条路。"""

    def __init__(
        self,
        client: FeishuClient,
        state: State,
        *,
        logger: Any = None,
        ws_factory: Any = None,
    ) -> None:
        super().__init__(name="legion-mail-feishu-poller", daemon=True)
        self.client = client
        self.state = state
        self._logger = logger
        self._ws_factory = ws_factory
        self._stop = threading.Event()
        self._ws: Any = None
        self.sink = FeishuEventSink(client, state, logger=logger)

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:  # pragma: no cover - 线程，靠测试里的 fake 覆盖
        self.state.set_connected(False)
        factory = self._ws_factory or build_ws_client
        try:
            ws = factory(self.client.app_id, self.client.app_secret, self.sink)
            self._ws = ws
            ws.start()  # 长连接：连上就一直阻塞在 SDK 的主循环里
        except Exception as e:  # noqa: BLE001 - 线程不能死
            self.state.set_last_error(f"长连接退出：{e!r}")
        finally:
            self.state.set_connected(False)
