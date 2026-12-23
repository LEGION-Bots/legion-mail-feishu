"""`server.py` —— 四个工具的契约形状（经 MCPServer 真走一遍 `call_tool`）。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from legion_mail_feishu.feishu import FeishuError
from legion_mail_feishu.server import App, build_server
from legion_mail_feishu.store import State
from tests.fake_feishu import FakeFeishu


def _call(mcp, name: str, args: dict | None = None) -> tuple[bool, dict[str, Any]]:
    res = asyncio.run(mcp.call_tool(name, args or {}))
    assert len(res.content) == 1
    block = res.content[0]
    assert block.type == "text"
    return bool(res.is_error), json.loads(block.text)


def _app(
    tmp_path: Path,
    *,
    fake: FakeFeishu | None = None,
    app_id: str = "cli_x",
    app_secret: str = "sec_x",
    connected: bool = True,
) -> App:
    state = State(tmp_path / "state.json")
    state.set_connected(connected)
    return App(
        app_id=app_id,
        app_secret=app_secret,
        state=state,
        client=fake if fake is not None else FakeFeishu(),
    )


def _item(i: int = 1) -> dict[str, Any]:
    return {
        "external_id": f"fs:oc_chat1:om_{i}",
        "from": "oc_chat1@feishu.local",
        "from_name": None,
        "subject": "",
        "text": f"m{i}",
        "timestamp": "2026-12-22T12:00:00Z",
        "reply_to": None,
        "attachments": [],
        "raw": None,
    }


# ───────────────────────── 工具面 ─────────────────────────


def test_exactly_four_contract_tool_names(tmp_path: Path):
    mcp = build_server(_app(tmp_path))
    tools = asyncio.run(mcp.list_tools())
    assert {t.name for t in tools} == {
        "mail_status",
        "mail_identity",
        "mail_poll",
        "mail_send",
    }


# ───────────────────────── mail_status ─────────────────────────


def test_status_without_credentials_is_not_ready_config(tmp_path: Path):
    app = App(app_id="", app_secret="", state=State(tmp_path / "state.json"), client=None)
    is_err, payload = _call(build_server(app), "mail_status")
    assert is_err is False  # mail_status 本身成功 —— 它就是在报「没就绪」
    assert payload["ready"] is False
    assert payload["channel"] == "feishu"
    assert payload["need"] == "config"
    assert payload["detail"]


def test_status_ready_when_credentials_ok_and_ws_connected(tmp_path: Path):
    is_err, payload = _call(build_server(_app(tmp_path)), "mail_status")
    assert is_err is False
    assert payload["ready"] is True
    assert payload["channel"] == "feishu"
    assert "测试助手" in payload["detail"]
    assert "ou_bot_1" in payload["detail"]


def test_status_ws_not_connected_is_not_ready_config(tmp_path: Path):
    app = _app(tmp_path, connected=False)
    is_err, payload = _call(build_server(app), "mail_status")
    assert is_err is False
    assert payload["ready"] is False
    assert payload["need"] == "config"
    assert "长连接" in payload["detail"]


def test_status_invalid_credential_needs_reauth(tmp_path: Path):
    fake = FakeFeishu()
    fake.fail_bot = FeishuError("飞书拒了 app 凭据（10014）", kind="not_ready", need="reauth")
    is_err, payload = _call(build_server(_app(tmp_path, fake=fake)), "mail_status")
    assert is_err is False
    assert payload["ready"] is False
    assert payload["need"] == "reauth"


def test_status_network_error_is_config(tmp_path: Path):
    fake = FakeFeishu()
    fake.fail_bot = FeishuError("连不上", kind="retryable")
    is_err, payload = _call(build_server(_app(tmp_path, fake=fake)), "mail_status")
    assert is_err is False
    assert payload["ready"] is False
    assert payload["need"] == "config"
    assert "连不上飞书" in payload["detail"]


# ───────────────────────── mail_identity ─────────────────────────


def test_identity_is_bot_open_id(tmp_path: Path):
    is_err, payload = _call(build_server(_app(tmp_path)), "mail_identity")
    assert is_err is False
    assert payload == {"identity": "botou_bot_1"}


def test_identity_without_credentials_is_null(tmp_path: Path):
    app = App(app_id="", app_secret="", state=State(tmp_path / "state.json"), client=None)
    is_err, payload = _call(build_server(app), "mail_identity")
    assert is_err is False
    assert payload == {"identity": None}


def test_identity_on_error_is_null(tmp_path: Path):
    fake = FakeFeishu()
    fake.fail_bot = FeishuError("boom", kind="retryable")
    is_err, payload = _call(build_server(_app(tmp_path, fake=fake)), "mail_identity")
    assert is_err is False
    assert payload == {"identity": None}


# ───────────────────────── mail_poll ─────────────────────────


def test_poll_not_ready_is_error_not_empty_batch(tmp_path: Path):
    """义务 2：未就绪时必须 isError（`not_ready`），不许回空 items。"""
    app = App(app_id="", app_secret="", state=State(tmp_path / "state.json"), client=None)
    is_err, payload = _call(build_server(app), "mail_poll", {"cursor": ""})
    assert is_err is True
    assert payload["kind"] == "not_ready"
    assert payload["need"] == "config"


def test_poll_ws_down_is_error_not_empty_batch(tmp_path: Path):
    app = _app(tmp_path, connected=False)
    is_err, payload = _call(build_server(app), "mail_poll", {"cursor": ""})
    assert is_err is True
    assert payload["kind"] == "not_ready"


def test_poll_returns_items_and_cursor(tmp_path: Path):
    app = _app(tmp_path)
    app.state.append_item(_item(1))
    is_err, payload = _call(build_server(app), "mail_poll", {"cursor": ""})
    assert is_err is False
    assert payload["next_cursor"] == "1"
    item = payload["items"][0]
    assert item["external_id"] == "fs:oc_chat1:om_1"
    assert item["from"] == "oc_chat1@feishu.local"
    assert item["attachments"] == []


def test_poll_same_cursor_twice_same_batch(tmp_path: Path):
    app = _app(tmp_path)
    app.state.append_item(_item(1))
    _, a = _call(build_server(app), "mail_poll", {"cursor": ""})
    _, b = _call(build_server(app), "mail_poll", {"cursor": ""})
    assert a == b


def test_poll_cursor_ack_clears_queue(tmp_path: Path):
    app = _app(tmp_path)
    app.state.append_item(_item(1))
    _, first = _call(build_server(app), "mail_poll", {"cursor": ""})
    _, second = _call(build_server(app), "mail_poll", {"cursor": first["next_cursor"]})
    assert second["items"] == []


def test_poll_bad_cursor_is_fatal(tmp_path: Path):
    app = _app(tmp_path)
    is_err, payload = _call(build_server(app), "mail_poll", {"cursor": "not-a-number"})
    assert is_err is True
    assert payload["kind"] == "fatal"


# ───────────────────────── mail_send ─────────────────────────


def test_send_requires_message_id(tmp_path: Path):
    is_err, payload = _call(
        build_server(_app(tmp_path)),
        "mail_send",
        {"message_id": "", "to": "oc_c1@feishu.local", "text": "hi"},
    )
    assert is_err is True
    assert payload["kind"] == "fatal"


def test_send_bad_domain_is_fatal(tmp_path: Path):
    is_err, payload = _call(
        build_server(_app(tmp_path)),
        "mail_send",
        {"message_id": "m1", "to": "oc_c1@telegram.local", "text": "hi"},
    )
    assert is_err is True and payload["kind"] == "fatal"


def test_send_local_must_look_like_chat_id(tmp_path: Path):
    is_err, payload = _call(
        build_server(_app(tmp_path)),
        "mail_send",
        {"message_id": "m1", "to": "ou_user1@feishu.local", "text": "hi"},
    )
    assert is_err is True and payload["kind"] == "fatal"
    assert "oc_" in payload["detail"]


def test_send_empty_text_and_attachments_is_fatal(tmp_path: Path):
    is_err, payload = _call(
        build_server(_app(tmp_path)),
        "mail_send",
        {"message_id": "m1", "to": "oc_c1@feishu.local", "text": "", "attachments": []},
    )
    assert is_err is True and payload["kind"] == "fatal"


def test_send_text_returns_receipt_and_hits_fake(tmp_path: Path):
    fake = FakeFeishu()
    is_err, receipt = _call(
        build_server(_app(tmp_path, fake=fake)),
        "mail_send",
        {"message_id": "m_1", "to": "oc_c1@feishu.local", "text": "你好"},
    )
    assert is_err is False
    assert receipt["external_id"].startswith("fs:oc_c1:om_out_")
    assert receipt["sent_at"] == "2024-12-23T12:00:00Z"
    assert fake.sent[0]["msg_type"] == "text"
    assert fake.sent[0]["content"] == {"text": "你好"}
    assert fake.sent[0]["chat_id"] == "oc_c1"


def test_send_is_idempotent_by_message_id(tmp_path: Path):
    fake = FakeFeishu()
    mcp = build_server(_app(tmp_path, fake=fake))
    args = {"message_id": "m_1", "to": "oc_c1@feishu.local", "text": "只发一次"}
    _, a = _call(mcp, "mail_send", args)
    _, b = _call(mcp, "mail_send", args)
    assert a == b
    assert len(fake.sent) == 1


def test_send_reply_to_ext_goes_to_reply_field(tmp_path: Path):
    fake = FakeFeishu()
    is_err, _ = _call(
        build_server(_app(tmp_path, fake=fake)),
        "mail_send",
        {
            "message_id": "m_2",
            "to": "oc_c1@feishu.local",
            "text": "回你",
            "reply_to_ext": "om_parent",
        },
    )
    assert is_err is False
    assert fake.sent[0]["reply_to"] == "om_parent"


def test_send_file_attachment_uploads_and_sends_file_message(tmp_path: Path):
    fake = FakeFeishu()
    f = tmp_path / "a.txt"
    f.write_text("hello", encoding="utf-8")
    is_err, receipt = _call(
        build_server(_app(tmp_path, fake=fake)),
        "mail_send",
        {
            "message_id": "m_3",
            "to": "oc_c1@feishu.local",
            "text": "",
            "attachments": [{"name": "报告.txt", "path": str(f)}],
        },
    )
    assert is_err is False
    assert receipt["external_id"]
    assert fake.uploads_file == [(str(f), "报告.txt")]
    assert fake.sent[0]["msg_type"] == "file"
    assert fake.sent[0]["content"] == {"file_key": "file_key_1"}


def test_send_image_attachment_uses_image_message(tmp_path: Path):
    fake = FakeFeishu()
    f = tmp_path / "pic.png"
    f.write_bytes(b"\x89PNG")
    is_err, _ = _call(
        build_server(_app(tmp_path, fake=fake)),
        "mail_send",
        {
            "message_id": "m_4",
            "to": "oc_c1@feishu.local",
            "text": "看图",
            "attachments": [{"name": "pic.png", "path": str(f)}],
        },
    )
    assert is_err is False
    assert fake.uploads_image == [str(f)]
    assert [m["msg_type"] for m in fake.sent] == ["text", "image"]
    assert fake.sent[1]["content"] == {"image_key": "img_key_1"}


def test_send_missing_attachment_path_is_fatal(tmp_path: Path):
    fake = FakeFeishu()
    is_err, payload = _call(
        build_server(_app(tmp_path, fake=fake)),
        "mail_send",
        {
            "message_id": "m_5",
            "to": "oc_c1@feishu.local",
            "text": "",
            "attachments": [{"name": "gone.txt", "path": str(tmp_path / "nope.txt")}],
        },
    )
    assert is_err is True and payload["kind"] == "fatal"
    assert fake.sent == []


def test_send_not_ready_is_error(tmp_path: Path):
    app = _app(tmp_path, connected=False)
    is_err, payload = _call(
        build_server(app),
        "mail_send",
        {"message_id": "m_6", "to": "oc_c1@feishu.local", "text": "hi"},
    )
    assert is_err is True
    assert payload["kind"] == "not_ready"


def test_send_upstream_failure_is_passed_through(tmp_path: Path):
    fake = FakeFeishu()
    fake.fail_send = FeishuError("被拒（230001）：invalid receive_id", kind="fatal", code=230001)
    is_err, payload = _call(
        build_server(_app(tmp_path, fake=fake)),
        "mail_send",
        {"message_id": "m_7", "to": "oc_c1@feishu.local", "text": "hi"},
    )
    assert is_err is True
    assert payload["kind"] == "fatal"
    assert "230001" in payload["detail"]
