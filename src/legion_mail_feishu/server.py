"""`legion-mail-feishu` —— 飞书（Lark）自建应用作为 legion 的一条 MCP 投递通道。

契约：`legion` 仓 `docs/plans/1229-mcp-mail-channel.md`。
同一个 MCP server 上四个固定名字的工具：

| 工具 | 干什么 |
|---|---|
| `mail_status` | 此刻能不能收发（`ready` / `channel` / `detail` / `need`） |
| `mail_identity` | 上游账号的稳定标识（`bot<open_id>`，从 bot/v3/info 现算） |
| `mail_poll` | 从本地队里拉一批（`cursor` → `items` + `next_cursor`） |
| `mail_send` | 发一条（按 `message_id` 幂等） |

⚠️ 返回必须**原样**是契约里那段 JSON：成功时 `content[0].text` = JSON；
失败时 `isError: true` 且 `content[0].text` = `{"kind","detail","need"?}`。
所以这里直接返回 `CallToolResult`，**不走** SDK 的异常包装
（SDK 会给 ToolError 的文本加 `Error executing tool <name>: ` 前缀 —— 那样就不是 JSON 了）。
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

from .feishu import FeishuClient, FeishuError
from .poller import Poller, rfc3339_from_ms
from .store import CursorError, State

CHANNEL = "feishu"
CHANNEL_DOMAIN = "feishu.local"
APP_ID_ENV = "FEISHU_APP_ID"
APP_SECRET_ENV = "FEISHU_APP_SECRET"

#: 这些后缀的附件走「图片」消息（能直接看），其余走「文件」消息。
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


# ───────────────────────── 契约里的两种返回 ─────────────────────────


def _ok(payload: dict[str, Any]) -> CallToolResult:
    text = json.dumps(payload, ensure_ascii=False)
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=False)


def _err(kind: str, detail: str, *, need: str | None = None) -> CallToolResult:
    payload: dict[str, Any] = {"kind": kind, "detail": detail}
    if kind == "not_ready":
        payload["need"] = need or "reauth"
    text = json.dumps(payload, ensure_ascii=False)
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


# ───────────────────────── 编排 ─────────────────────────


class App:
    """四个工具的全部逻辑。测试注入 `client`（假的 FeishuClient）就能跑。"""

    def __init__(
        self,
        *,
        app_id: str,
        app_secret: str,
        state: State,
        client: FeishuClient | None = None,
        bot_ttl: float = 60.0,
    ) -> None:
        self.app_id = (app_id or "").strip()
        self.app_secret = (app_secret or "").strip()
        self.state = state
        self.client = (
            client
            if client is not None
            else (FeishuClient(self.app_id, self.app_secret) if self.app_id and self.app_secret else None)
        )
        self._bot_ttl = bot_ttl
        self._bot_cache: tuple[float, dict[str, Any]] | None = None
        self.poller: Poller | None = None

    # ───── 就绪 ─────

    def bot_info(self) -> dict[str, Any]:
        """缓存 60 秒的 `bot/v3/info`（每次 `mail_status` 都打网络没必要）。"""
        now = time.monotonic()
        if self._bot_cache is not None and now - self._bot_cache[0] < self._bot_ttl:
            return self._bot_cache[1]
        assert self.client is not None
        bot = self.client.bot_info()
        self._bot_cache = (now, bot)
        return bot

    def status_payload(self) -> dict[str, Any]:
        """`mail_status` 的返回（契约表）。**不抛异常** —— 失败也要有那一格。"""
        if not self.app_id or not self.app_secret or self.client is None:
            return {
                "ready": False,
                "channel": CHANNEL,
                "detail": (
                    f"没有 {APP_ID_ENV} / {APP_SECRET_ENV} —— 在 MCP 面板装这个 server 时"
                    "填飞书自建应用的 App ID 和 App Secret"
                ),
                "need": "config",
            }
        try:
            bot = self.bot_info()
        except FeishuError as e:
            if e.kind == "not_ready":
                return {
                    "ready": False,
                    "channel": CHANNEL,
                    "detail": e.detail,
                    "need": e.need,
                }
            return {
                "ready": False,
                "channel": CHANNEL,
                "detail": f"连不上飞书：{e.detail}",
                "need": "config",
            }
        name = bot.get("app_name") or "飞书应用"
        open_id = bot.get("open_id") or ""
        if not self.state.connected:
            last = self.state.last_error
            detail = f"飞书凭据可用（{name}），但长连接未建立"
            detail += f" —— {last}" if last else " —— 正在连接"
            return {"ready": False, "channel": CHANNEL, "detail": detail, "need": "config"}
        return {
            "ready": True,
            "channel": CHANNEL,
            "detail": f"已连上 {name}（bot {open_id}）；长连接在线",
        }

    def _require_ready(self) -> None:
        status = self.status_payload()
        if not status["ready"]:
            raise FeishuError(
                status["detail"],
                kind="not_ready",
                need=status.get("need") or "reauth",
            )

    # ───── 身份 ─────

    def identity_payload(self) -> dict[str, Any]:
        if not self.app_id or not self.app_secret or self.client is None:
            return {"identity": None}
        try:
            bot = self.bot_info()
        except FeishuError:
            return {"identity": None}
        open_id = bot.get("open_id")
        return {"identity": f"bot{open_id}" if open_id else None}

    # ───── 入站 ─────

    def poll_payload(self, cursor: str) -> dict[str, Any]:
        self._require_ready()
        try:
            return self.state.poll(cursor)
        except CursorError as e:
            raise FeishuError(str(e), kind="fatal") from e

    # ───── 出站 ─────

    def send_payload(
        self,
        *,
        message_id: str,
        to: str,
        subject: str = "",
        text: str = "",
        reply_to_ext: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        # 契约义务 1：按 message_id 幂等 —— 发了的再投，回同一个回执
        if not message_id:
            raise FeishuError("message_id 是空的 —— 没有幂等键就不许发", kind="fatal")

        cached = self.state.get_sent(message_id)
        if cached is not None:
            return cached

        self._require_ready()
        assert self.client is not None

        chat_id = parse_to(to)
        reply_to = _parse_reply_to(reply_to_ext)
        atts = list(attachments or [])
        body = text or ""
        if not body.strip() and not atts:
            raise FeishuError("text 和 attachments 都是空的 —— 没什么可发的", kind="fatal")

        first_msg: dict[str, Any] | None = None

        if body.strip():
            first_msg = self.client.send_text(chat_id, body, reply_to_message_id=reply_to)

        for a in atts:
            path = a.get("path")
            name = a.get("name") or (os.path.basename(path) if path else "")
            if not path:
                raise FeishuError("附件缺 path", kind="fatal")
            if not Path(path).is_file():
                raise FeishuError(f"附件不存在：{path}", kind="fatal")
            if Path(name or path).suffix.lower() in IMAGE_SUFFIXES:
                image_key = self.client.upload_image(path)
                msg = self.client.send_message(
                    chat_id,
                    msg_type="image",
                    content={"image_key": image_key},
                    reply_to_message_id=reply_to,
                )
            else:
                file_key = self.client.upload_file(path, file_name=name or os.path.basename(path))
                msg = self.client.send_message(
                    chat_id,
                    msg_type="file",
                    content={"file_key": file_key},
                    reply_to_message_id=reply_to,
                )
            if first_msg is None:
                first_msg = msg

        assert first_msg is not None
        om_id = first_msg.get("message_id")
        if not om_id:
            raise FeishuError("飞书回了消息但没有 message_id", kind="fatal")
        create_time = first_msg.get("create_time")
        sent_at = (
            rfc3339_from_ms(create_time)
            if create_time
            else datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        receipt = {
            "external_id": f"fs:{chat_id}:{om_id}",
            "sent_at": sent_at,
        }
        self.state.remember_sent(message_id, receipt)
        return receipt

    # ───── 后台长连接 ─────

    def start_poller(self) -> None:
        if self.client is None or self.poller is not None:
            return
        self.poller = Poller(self.client, self.state)
        self.poller.start()

    def stop_poller(self) -> None:
        if self.poller is not None:
            self.poller.stop()
            self.poller = None


# ───────────────────────── 地址 ─────────────────────────


def parse_to(to: str) -> str:
    """`<chat_id>@feishu.local` → chat_id（`oc_` 开头）。不是这个形状 ⇒ fatal。"""
    local, sep, domain = (to or "").partition("@")
    if not sep or not local:
        raise FeishuError(f"to {to!r} 不是合法地址（要 oc_...@feishu.local）", kind="fatal")
    if domain.lower() != CHANNEL_DOMAIN:
        raise FeishuError(
            f"to {to!r} 的域是 {domain!r}，不是 {CHANNEL_DOMAIN} —— 这封信不该这条通道发",
            kind="fatal",
        )
    if not local.startswith("oc_"):
        raise FeishuError(
            f"to {to!r} 的 local 不像飞书 chat_id（要 oc_ 开头）—— 地址的 local 是会话，不是人",
            kind="fatal",
        )
    return local


def _parse_reply_to(reply_to_ext: str | None) -> str | None:
    if reply_to_ext is None:
        return None
    s = str(reply_to_ext).strip()
    return s or None


# ───────────────────────── MCP 接线 ─────────────────────────


def _call(fn: Callable[[], CallToolResult]) -> CallToolResult:
    """把 `FeishuError` 翻成契约的错误 JSON；别的异常不许变成 `retryable`。"""
    try:
        return fn()
    except FeishuError as e:
        return _err(e.kind, e.detail, need=e.need)
    except Exception as e:  # noqa: BLE001
        # 认不出来的错 ⇒ fatal（跟 McpAdapter 对「认不出来」的处理一致）
        return _err("fatal", f"legion-mail-feishu 内部错误：{type(e).__name__}: {e}")


def build_server(app: App) -> MCPServer:
    mcp = MCPServer(
        name="legion-mail-feishu",
        instructions=(
            "飞书（Lark）自建应用作为 legion 的一条 MCP 投递通道。"
            "四个工具：mail_status / mail_identity / mail_poll / mail_send。"
        ),
    )

    @mcp.tool(structured_output=False)
    def mail_status() -> CallToolResult:
        """此刻能不能收发：{ready, channel, detail, need?}"""
        return _call(lambda: _ok(app.status_payload()))

    @mcp.tool(structured_output=False)
    def mail_identity() -> CallToolResult:
        """上游账号的稳定标识：{identity}（飞书 bot 的 open_id，换应用会变）"""
        return _call(lambda: _ok(app.identity_payload()))

    @mcp.tool(structured_output=False)
    def mail_poll(cursor: str = "") -> CallToolResult:
        """从本地队里拉一批：入参 {cursor}（第一次是空串），返回 {items, next_cursor}"""
        return _call(lambda: _ok(app.poll_payload(cursor)))

    @mcp.tool(structured_output=False)
    def mail_send(
        message_id: str,
        to: str,
        subject: str = "",
        text: str = "",
        reply_to_ext: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> CallToolResult:
        """发一条（按 message_id 幂等）：返回 {external_id, sent_at}"""
        return _call(
            lambda: _ok(
                app.send_payload(
                    message_id=message_id,
                    to=to,
                    subject=subject,
                    text=text,
                    reply_to_ext=reply_to_ext,
                    attachments=attachments,
                )
            )
        )

    return mcp


def app_from_env() -> App:
    return App(
        app_id=os.environ.get(APP_ID_ENV, ""),
        app_secret=os.environ.get(APP_SECRET_ENV, ""),
        state=State(),
    )
