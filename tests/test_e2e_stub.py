"""真 HTTP 的冒烟：本地起一个假飞书开放平台（http.server），走 FeishuClient 全链路。

不是替代 MockTransport 单测 —— 是证明「真 httpx → 真 JSON → 真解析」的那一段没写歪。
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from legion_mail_feishu.feishu import FeishuClient
from legion_mail_feishu.poller import FeishuEventSink
from legion_mail_feishu.server import App, build_server
from legion_mail_feishu.store import State
from tests.fake_feishu import make_event
from tests.test_server import _call


class StubFeishu(BaseHTTPRequestHandler):
    sent: list[dict[str, Any]] = []
    resources: dict[str, bytes] = {}
    next_id = 900

    def log_message(self, *args):  # 静音
        pass

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            data = {}
        path = urlparse(self.path).path
        if path.endswith("/tenant_access_token/internal"):
            return self._json(200, {"code": 0, "tenant_access_token": "t-stub", "expire": 7200})
        if path == "/open-apis/im/v1/messages":
            StubFeishu.next_id += 1
            StubFeishu.sent.append({"body": data, "query": parse_qs(urlparse(self.path).query)})
            return self._json(
                200,
                {
                    "code": 0,
                    "data": {"message_id": f"om_out_{StubFeishu.next_id}", "create_time": "1734955200000"},
                },
            )
        return self._json(400, {"code": 404, "msg": "no route"})

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        if path == "/open-apis/bot/v3/info":
            return self._json(200, {"code": 0, "bot": {"app_name": "stub 助手", "open_id": "ou_stub"}})
        # /open-apis/im/v1/messages/<mid>/resources/<key>
        if "/resources/" in path:
            key = path.rsplit("/", 1)[-1]
            body = StubFeishu.resources.get(key)
            if body is None:
                return self._json(404, {"code": 234001, "msg": "resource not found"})
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        return self._json(404, {"code": 404, "msg": "no route"})


@pytest.fixture()
def stub_server():
    StubFeishu.sent = []
    StubFeishu.resources = {"img_stub": b"IMGDATA"}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), StubFeishu)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def test_full_path_over_real_http(tmp_path, stub_server):
    client = FeishuClient("cli_x", "sec_x", base_url=stub_server)
    state = State(tmp_path / "state.json")
    state.set_connected(True)
    app = App(app_id="cli_x", app_secret="sec_x", state=state, client=client)
    mcp = build_server(app)

    err, st = _call(mcp, "mail_status")
    assert err is False and st["ready"] is True and "stub 助手" in st["detail"]

    err, ident = _call(mcp, "mail_identity")
    assert err is False and ident == {"identity": "botou_stub"}

    # 「上游」推了一条事件 → sink 落进本地队
    sink = FeishuEventSink(client, state)
    sink.ingest_event(
        make_event(
            message_id="om_in_1", chat_id="oc_chat7", message_type="image", content={"image_key": "img_stub"}
        )
    )
    sink.ingest_event(make_event(message_id="om_in_2", chat_id="oc_chat7", text="ping"))

    err, batch = _call(mcp, "mail_poll", {"cursor": ""})
    assert err is False
    assert len(batch["items"]) == 2
    first = batch["items"][0]
    assert first["from"] == "oc_chat7@feishu.local"
    assert first["attachments"][0]["bytes"]["kind"] == "base64"
    assert batch["items"][1]["text"] == "ping"
    assert batch["next_cursor"] == "2"

    err, receipt = _call(
        mcp,
        "mail_send",
        {"message_id": "m_7", "to": "oc_chat7@feishu.local", "subject": "", "text": "pong"},
    )
    assert err is False
    assert receipt["external_id"].startswith("fs:oc_chat7:om_out_")
    assert StubFeishu.sent[0]["query"]["receive_id_type"] == ["chat_id"]
    assert StubFeishu.sent[0]["body"]["receive_id"] == "oc_chat7"
    assert json.loads(StubFeishu.sent[0]["body"]["content"]) == {"text": "pong"}
