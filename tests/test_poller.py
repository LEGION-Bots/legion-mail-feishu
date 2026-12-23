"""`poller.py` —— 事件 → InboundItem、去重、长连接线程接线。"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

from legion_mail_feishu.feishu import FeishuError
from legion_mail_feishu.poller import (
    FeishuEventSink,
    Poller,
    build_item,
    build_ws_client,
    extract_text,
    parse_content,
    rfc3339_from_ms,
)
from legion_mail_feishu.store import State
from tests.fake_feishu import FakeFeishu, make_event

# ───────────────────────── build_item ─────────────────────────


def test_build_item_text_message():
    ev = make_event(message_id="om_1", chat_id="oc_c1", text="你好")
    item = build_item(ev["event"], FakeFeishu())
    assert item is not None
    assert item["external_id"] == "fs:oc_c1:om_1"
    assert item["from"] == "oc_c1@feishu.local"
    assert item["text"] == "你好"
    assert item["attachments"] == []
    assert item["timestamp"] == "2024-12-23T12:00:00Z"  # 1734955200000ms
    assert item["from_name"] is None
    assert item["subject"] == ""
    assert item["reply_to"] is None


def test_build_item_reply_sets_reply_to_parent():
    ev = make_event(message_id="om_2", parent_id="om_1")
    item = build_item(ev["event"], FakeFeishu())
    assert item is not None and item["reply_to"] == "om_1"


def test_mentions_placeholder_replaced_with_name():
    content = {"text": "@_user_1 你看这个"}
    mentions = [{"key": "@_user_1", "name": "张三", "id": {"open_id": "ou_1"}}]
    ev = make_event(content=content, mentions=mentions)
    item = build_item(ev["event"], FakeFeishu())
    assert item is not None and item["text"] == "@张三 你看这个"


def test_post_message_is_flattened_with_title_and_lines():
    content = {
        "title": "标题",
        "content": [
            [{"tag": "text", "text": "第一行"}, {"tag": "at", "user_name": "李四"}],
            [{"tag": "text", "text": "第二行"}],
        ],
    }
    ev = make_event(message_type="post", content=content)
    item = build_item(ev["event"], FakeFeishu())
    assert item is not None
    assert item["text"] == "标题\n第一行@李四\n第二行"


def test_post_with_locale_wrapper_is_flattened():
    content = {"zh_cn": {"title": "T", "content": [[{"tag": "text", "text": "body"}]]}}
    assert extract_text("post", content, []) == "T\nbody"


def test_image_message_downloads_and_base64s():
    fake = FakeFeishu()
    fake.resources["img_k1"] = (b"PNGDATA", "image/png")
    ev = make_event(message_type="image", content={"image_key": "img_k1"})
    item = build_item(ev["event"], fake)
    assert item is not None
    assert item["text"] == ""
    assert len(item["attachments"]) == 1
    a = item["attachments"][0]
    assert a["external_ref"] == "img_k1"
    assert a["bytes"]["kind"] == "base64"
    assert base64.b64decode(a["bytes"]["data"]) == b"PNGDATA"
    assert a["mime"] == "image/png"


def test_file_message_keeps_filename_and_mime():
    fake = FakeFeishu()
    fake.resources["file_k1"] = (b"PDFBYTES", "application/pdf")
    ev = make_event(message_type="file", content={"file_key": "file_k1", "file_name": "报告.pdf"})
    item = build_item(ev["event"], fake)
    assert item is not None
    a = item["attachments"][0]
    assert a["filename"] == "报告.pdf"
    assert a["mime"] == "application/pdf"


def test_download_failure_is_unavailable_not_batch_failure():
    fake = FakeFeishu()
    fake.fail_download = FeishuError("boom", kind="retryable")
    ev = make_event(message_type="image", content={"image_key": "img_k1"})
    item = build_item(ev["event"], fake)
    assert item is not None
    a = item["attachments"][0]
    assert a["bytes"]["kind"] == "unavailable"
    assert "boom" in a["bytes"]["reason"]
    assert a["bytes"]["upstream"] == {"file_key": "img_k1"}


def test_oversized_attachment_is_unavailable():
    fake = FakeFeishu()
    big = b"x" * (3 * 1024 * 1024 + 100)  # base64 后 > 4 MiB
    fake.resources["img_big"] = (big, "image/png")
    ev = make_event(message_type="image", content={"image_key": "img_big"})
    item = build_item(ev["event"], fake)
    assert item is not None
    a = item["attachments"][0]
    assert a["bytes"]["kind"] == "unavailable"
    assert "太大" in a["bytes"]["reason"]


def test_offline_client_marks_attachment_unavailable():
    ev = make_event(message_type="image", content={"image_key": "img_k1"})
    item = build_item(ev["event"], None)
    assert item is not None
    assert item["attachments"][0]["bytes"]["kind"] == "unavailable"


def test_build_item_without_message_id_is_none():
    assert build_item({}, FakeFeishu()) is None
    assert build_item({"message": {"chat_id": "oc_1"}}, FakeFeishu()) is None


def test_rfc3339_from_ms_and_parse_content_edge_cases():
    assert rfc3339_from_ms("0") == "1970-01-01T00:00:00Z"
    assert rfc3339_from_ms(None) == "1970-01-01T00:00:00Z"
    assert parse_content("{bad json") == {}
    assert parse_content('{"a":1}') == {"a": 1}


# ───────────────────────── FeishuEventSink ─────────────────────────


def _sink(tmp_path: Path, fake: FakeFeishu | None = None) -> tuple[FeishuEventSink, State]:
    state = State(tmp_path / "state.json")
    return FeishuEventSink(fake or FakeFeishu(), state), state


def test_sink_ingests_message_event_into_queue(tmp_path: Path):
    sink, state = _sink(tmp_path)
    sink.ingest_event(make_event(message_id="om_1", text="hi"))
    batch = state.poll("")
    assert len(batch["items"]) == 1 and batch["items"][0]["text"] == "hi"


def test_sink_ignores_other_event_types(tmp_path: Path):
    sink, state = _sink(tmp_path)
    sink.ingest_event(make_event(event_type="im.chat.member.bot.added_v1"))
    assert state.poll("")["items"] == []


def test_sink_dedupes_same_message_id(tmp_path: Path):
    sink, state = _sink(tmp_path)
    ev = make_event(message_id="om_same")
    sink.ingest_event(ev)
    sink.ingest_event(ev)
    assert len(state.poll("")["items"]) == 1


def test_sink_do_without_validation_takes_raw_bytes(tmp_path: Path):
    sink, state = _sink(tmp_path)
    payload = json.dumps(make_event(message_id="om_bytes")).encode("utf-8")
    assert sink._do_without_validation(payload) is None
    assert len(state.poll("")["items"]) == 1


def test_sink_bad_json_sets_last_error_without_raising(tmp_path: Path):
    sink, state = _sink(tmp_path)
    sink._do_without_validation(b"{not json")
    assert state.last_error and "JSON" in state.last_error


def test_sink_marks_connected_and_clears_last_error(tmp_path: Path):
    sink, state = _sink(tmp_path)
    state.set_last_error("旧的错")
    sink.mark_connected()
    assert state.connected is True
    assert state.last_error is None
    sink.mark_disconnected()
    assert state.connected is False


# ───────────────────────── Poller（假 ws factory） ─────────────────────────


class FakeWS:
    def __init__(
        self, events: list[dict[str, Any]], sink: FeishuEventSink, state: State, fail: Exception | None = None
    ) -> None:
        self.events = events
        self.sink = sink
        self.state = state
        self.fail = fail
        self.connected_during_start = False

    def start(self) -> None:
        self.sink.mark_connected()
        self.connected_during_start = self.state.connected
        for ev in self.events:
            self.sink._do_without_validation(json.dumps(ev).encode("utf-8"))
        if self.fail is not None:
            raise self.fail
        self.sink.mark_disconnected()


def test_poller_runs_ws_and_ingests(tmp_path: Path):
    state = State(tmp_path / "state.json")
    fake = FakeFeishu()
    holder: dict[str, Any] = {}

    def factory(app_id, app_secret, sink):
        ws = FakeWS([make_event(message_id="om_9")], sink, state)
        holder["ws"] = ws
        return ws

    p = Poller(fake, state, ws_factory=factory)
    p.start()
    p.join(5)
    assert holder["ws"].connected_during_start is True
    assert state.connected is False  # start() 返回 ⇒ 断开
    assert state.poll("")["items"][0]["external_id"] == "fs:oc_chat1:om_9"


def test_poller_ws_exception_sets_last_error_and_disconnected(tmp_path: Path):
    state = State(tmp_path / "state.json")
    p = Poller(
        FakeFeishu(),
        state,
        ws_factory=lambda a, b, sink: FakeWS([], sink, state, fail=RuntimeError("连不上")),
    )
    p.start()
    p.join(5)
    assert state.connected is False
    assert state.last_error and "连不上" in state.last_error


def test_build_ws_client_constructs_sdk_client_without_network(tmp_path: Path):
    state = State(tmp_path / "state.json")
    sink = FeishuEventSink(FakeFeishu(), state)
    ws = build_ws_client("cli_x", "sec_x", sink)
    assert hasattr(ws, "start")
    assert ws._event_handler is sink
