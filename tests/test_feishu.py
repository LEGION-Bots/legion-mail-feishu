"""`feishu.py` —— 协议层的错误分类与请求形状（httpx.MockTransport，不打网络）。"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from legion_mail_feishu.feishu import CODE_TOKEN_INVALID, FeishuClient, FeishuError

BASE = "https://open.feishu.cn"


class Recorder:
    """一个最小的飞书路由：记下每次请求，按 path 回不同 payload。"""

    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []
        self.token_calls = 0
        self.token_responses: list[httpx.Response] = []
        self.handlers: dict[str, Any] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path
        if path.endswith("/tenant_access_token/internal"):
            self.token_calls += 1
            if self.token_responses:
                return self.token_responses.pop(0)
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-ok", "expire": 7200})
        fn = self.handlers.get(path)
        if fn is None:
            return httpx.Response(404, json={"code": 404, "msg": "no route"})
        return fn(request)


def _client(recorder: Recorder) -> FeishuClient:
    http = httpx.Client(transport=httpx.MockTransport(recorder))
    return FeishuClient("cli_x", "sec_x", base_url=BASE, http=http)


# ───────────────────────── token ─────────────────────────


def test_token_is_cached_between_calls():
    rec = Recorder()
    rec.handlers["/open-apis/bot/v3/info"] = lambda r: httpx.Response(200, json={"code": 0, "bot": {}})
    c = _client(rec)
    c.bot_info()
    c.bot_info()
    assert rec.token_calls == 1


def test_token_rejected_is_not_ready_reauth():
    rec = Recorder()
    rec.token_responses = [httpx.Response(200, json={"code": 10014, "msg": "app secret invalid"})]
    c = _client(rec)
    with pytest.raises(FeishuError) as ei:
        c.tenant_token()
    assert ei.value.kind == "not_ready"
    assert ei.value.need == "reauth"
    assert ei.value.code == 10014


def test_token_network_error_is_retryable():
    def boom(request):
        raise httpx.ConnectError("no route", request=request)

    http = httpx.Client(transport=httpx.MockTransport(boom))
    c = FeishuClient("cli_x", "sec_x", base_url=BASE, http=http)
    with pytest.raises(FeishuError) as ei:
        c.tenant_token()
    assert ei.value.kind == "retryable"


def test_token_500_is_retryable():
    rec = Recorder()
    rec.token_responses = [httpx.Response(502, text="bad gateway")]
    c = _client(rec)
    with pytest.raises(FeishuError) as ei:
        c.tenant_token()
    assert ei.value.kind == "retryable"


# ───────────────────────── 发消息 ─────────────────────────


def test_send_text_posts_to_messages_with_chat_id():
    rec = Recorder()
    rec.handlers["/open-apis/im/v1/messages"] = lambda r: httpx.Response(
        200, json={"code": 0, "data": {"message_id": "om_9", "create_time": "1700000000000"}}
    )
    c = _client(rec)
    out = c.send_text("oc_123", "你好")
    assert out["message_id"] == "om_9"
    req = rec.calls[-1]
    assert req.url.params["receive_id_type"] == "chat_id"
    assert req.headers["authorization"] == "Bearer t-ok"
    body = json.loads(req.content)
    assert body["receive_id"] == "oc_123"
    assert body["msg_type"] == "text"
    assert json.loads(body["content"]) == {"text": "你好"}


def test_reply_uses_reply_endpoint():
    rec = Recorder()
    rec.handlers["/open-apis/im/v1/messages/om_parent/reply"] = lambda r: httpx.Response(
        200, json={"code": 0, "data": {"message_id": "om_reply", "create_time": "1700000000000"}}
    )
    c = _client(rec)
    out = c.send_text("oc_123", "回你", reply_to_message_id="om_parent")
    assert out["message_id"] == "om_reply"
    assert rec.calls[-1].url.path.endswith("/om_parent/reply")


def test_token_invalid_refreshes_once_and_retries():
    rec = Recorder()
    state = {"sent": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["sent"] += 1
        if state["sent"] == 1:
            return httpx.Response(400, json={"code": CODE_TOKEN_INVALID, "msg": "Invalid access token"})
        return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_ok", "create_time": "1"}})

    rec.handlers["/open-apis/im/v1/messages"] = handler
    c = _client(rec)
    out = c.send_text("oc_123", "hi")
    assert out["message_id"] == "om_ok"
    assert state["sent"] == 2
    assert rec.token_calls == 2  # 第一次记得的 token 被作废，重取了一次


def test_token_invalid_twice_is_not_ready():
    rec = Recorder()
    rec.handlers["/open-apis/im/v1/messages"] = lambda r: httpx.Response(
        400, json={"code": CODE_TOKEN_INVALID, "msg": "Invalid access token"}
    )
    c = _client(rec)
    with pytest.raises(FeishuError) as ei:
        c.send_text("oc_123", "hi")
    assert ei.value.kind == "not_ready"
    assert ei.value.need == "reauth"


def test_invalid_receive_id_is_fatal():
    rec = Recorder()
    rec.handlers["/open-apis/im/v1/messages"] = lambda r: httpx.Response(
        400, json={"code": 230001, "msg": "invalid receive_id"}
    )
    c = _client(rec)
    with pytest.raises(FeishuError) as ei:
        c.send_text("oc_nope", "hi")
    assert ei.value.kind == "fatal"
    assert "230001" in ei.value.detail


def test_rate_limited_is_retryable():
    rec = Recorder()
    rec.handlers["/open-apis/im/v1/messages"] = lambda r: httpx.Response(
        200, json={"code": 99991400, "msg": "frequency limit"}
    )
    c = _client(rec)
    with pytest.raises(FeishuError) as ei:
        c.send_text("oc_123", "hi")
    assert ei.value.kind == "retryable"


def test_500_is_retryable():
    rec = Recorder()
    rec.handlers["/open-apis/im/v1/messages"] = lambda r: httpx.Response(503, text="busy")
    c = _client(rec)
    with pytest.raises(FeishuError) as ei:
        c.send_text("oc_123", "hi")
    assert ei.value.kind == "retryable"


# ───────────────────────── 附件 ─────────────────────────


def test_upload_file_sends_multipart_and_returns_file_key():
    rec = Recorder()
    rec.handlers["/open-apis/im/v1/files"] = lambda r: httpx.Response(
        200, json={"code": 0, "data": {"file_key": "file_v3_abc"}}
    )
    c = _client(rec)
    key = c.upload_file(__file__, file_name="a.txt")
    assert key == "file_v3_abc"
    body = rec.calls[-1].content
    assert b"file_type" in body and b"stream" in body and b"a.txt" in body


def test_upload_image_returns_image_key():
    rec = Recorder()
    rec.handlers["/open-apis/im/v1/images"] = lambda r: httpx.Response(
        200, json={"code": 0, "data": {"image_key": "img_v3_abc"}}
    )
    c = _client(rec)
    assert c.upload_image(__file__) == "img_v3_abc"


def test_download_resource_returns_bytes_and_content_type():
    rec = Recorder()
    rec.handlers["/open-apis/im/v1/messages/om_1/resources/file_k"] = lambda r: httpx.Response(
        200,
        content=b"hello bytes",
        headers={"content-type": "text/plain"},
    )
    c = _client(rec)
    data, ctype = c.download_resource("om_1", "file_k", resource_type="file")
    assert data == b"hello bytes"
    assert ctype == "text/plain"
    assert rec.calls[-1].url.params["type"] == "file"


def test_download_resource_error_json_is_classified():
    rec = Recorder()
    rec.handlers["/open-apis/im/v1/messages/om_1/resources/file_k"] = lambda r: httpx.Response(
        400, json={"code": 234001, "msg": "resource not found"}
    )
    c = _client(rec)
    with pytest.raises(FeishuError) as ei:
        c.download_resource("om_1", "file_k")
    assert ei.value.kind == "fatal"
    assert ei.value.code == 234001
