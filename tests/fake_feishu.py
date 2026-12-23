"""测试用的假飞书客户端 + 事件工厂 —— 跟 `FeishuClient` 同一套方法名，不打网络。"""

from __future__ import annotations

import json
from typing import Any

from legion_mail_feishu.feishu import FeishuError


class FakeFeishu:
    def __init__(self, app_name: str = "测试助手", open_id: str = "ou_bot_1") -> None:
        self.app_id = "cli_fake"
        self.app_secret = "sec_fake"
        self.bot = {"app_name": app_name, "open_id": open_id}
        self.sent: list[dict[str, Any]] = []
        self.uploads_image: list[str] = []
        self.uploads_file: list[tuple[str, str | None]] = []
        self.resources: dict[str, tuple[bytes, str | None]] = {}
        self.fail_bot: FeishuError | None = None
        self.fail_send: FeishuError | None = None
        self.fail_download: FeishuError | None = None
        self._next = 5000

    # ───── 读 ─────

    def bot_info(self) -> dict[str, Any]:
        if self.fail_bot is not None:
            raise self.fail_bot
        return dict(self.bot)

    def download_resource(
        self, message_id: str, file_key: str, *, resource_type: str = "file"
    ) -> tuple[bytes, str | None]:
        if self.fail_download is not None:
            raise self.fail_download
        if file_key not in self.resources:
            raise FeishuError(f"资源 {file_key} 不存在（404）", kind="retryable")
        return self.resources[file_key]

    # ───── 写 ─────

    def send_message(
        self,
        chat_id: str,
        *,
        msg_type: str = "text",
        content: dict[str, Any] | None = None,
        reply_to_message_id: str | None = None,
    ) -> dict[str, Any]:
        if self.fail_send is not None:
            raise self.fail_send
        self._next += 1
        m = {
            "message_id": f"om_out_{self._next}",
            "create_time": "1734955200000",
            "chat_id": chat_id,
            "msg_type": msg_type,
            "content": content,
            "reply_to": reply_to_message_id,
        }
        self.sent.append(m)
        return m

    def send_text(self, chat_id: str, text: str, *, reply_to_message_id: str | None = None) -> dict[str, Any]:
        return self.send_message(
            chat_id,
            msg_type="text",
            content={"text": text},
            reply_to_message_id=reply_to_message_id,
        )

    def upload_image(self, path: str) -> str:
        self.uploads_image.append(path)
        return f"img_key_{len(self.uploads_image)}"

    def upload_file(self, path: str, *, file_name: str | None = None) -> str:
        self.uploads_file.append((path, file_name))
        return f"file_key_{len(self.uploads_file)}"


def make_event(
    *,
    message_id: str = "om_1",
    chat_id: str = "oc_chat1",
    text: str = "hello",
    message_type: str = "text",
    content: dict[str, Any] | None = None,
    chat_type: str = "p2p",
    create_time: str = "1734955200000",
    parent_id: str | None = None,
    mentions: list[dict[str, Any]] | None = None,
    event_type: str = "im.message.receive_v1",
    sender_open_id: str = "ou_user1",
) -> dict[str, Any]:
    """一整段飞书事件（header + event），跟长连接推过来那个 JSON 同形。"""
    if content is None:
        content = {"text": text}
    message: dict[str, Any] = {
        "message_id": message_id,
        "chat_id": chat_id,
        "chat_type": chat_type,
        "message_type": message_type,
        "content": json.dumps(content, ensure_ascii=False),
        "create_time": create_time,
    }
    if parent_id:
        message["parent_id"] = parent_id
    if mentions:
        message["mentions"] = mentions
    return {
        "schema": "2.0",
        "header": {"event_type": event_type, "event_id": "evt_1"},
        "event": {
            "sender": {"sender_id": {"open_id": sender_open_id}, "sender_type": "user"},
            "message": message,
        },
    }
