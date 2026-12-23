"""飞书（Lark）开放平台的最小 HTTP 客户端（只碰协议层，不碰编排）。

凭据：`FEISHU_APP_ID` / `FEISHU_APP_SECRET` 从环境变量来（MCP 配置里 `${secret:...}` 展开的），
**不进任何工具参数** —— 契约里「凭据不进契约」那条。

错误分三档，跟契约的错误形状对齐（`kind ∈ {not_ready, retryable, fatal}`）：

| 上游 | kind | need |
|---|---|---|
| tenant_access_token 被拒（10014 app secret invalid…） | not_ready | reauth |
| 99991663 token 无效 —— 刷一次还是不行 | not_ready | reauth |
| 限流 99991400 / HTTP 429 / 5xx / 网络错 / 超时 | retryable | — |
| 其它非 0 的 code（230001 参数错、99991672 权限不足…） | fatal | — |
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any

import httpx

API_BASE = "https://open.feishu.cn"

CODE_OK = 0
CODE_TOKEN_INVALID = 99991663
CODE_RATE_LIMITED = 99991400


class FeishuError(Exception):
    """一次飞书 API 调用的失败。`kind` 直接对应契约里的三档。"""

    def __init__(
        self,
        detail: str,
        *,
        kind: str = "retryable",
        need: str = "reauth",
        code: int | None = None,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.kind = kind
        self.need = need
        self.code = code

    def contract_payload(self) -> dict[str, Any]:
        """契约里 `isError` 的那段 JSON。"""
        out: dict[str, Any] = {"kind": self.kind, "detail": self.detail}
        if self.kind == "not_ready":
            out["need"] = self.need
        return out


class FeishuClient:
    """飞书开放平台的同步薄封装：tenant_access_token 缓存 + 发消息 + 传/下附件。"""

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        base_url: str | None = None,
        timeout: float = 30.0,
        http: httpx.Client | None = None,
    ) -> None:
        self.app_id = (app_id or "").strip()
        self.app_secret = (app_secret or "").strip()
        self.base = (base_url or os.environ.get("LEGION_MAIL_FEISHU_API_BASE") or API_BASE).rstrip("/")
        self._timeout = timeout
        self._http = http or httpx.Client(timeout=timeout)
        self._lock = threading.RLock()
        self._token: str | None = None
        self._token_exp: float = 0.0

    # ───────────────────────── token ─────────────────────────

    def invalidate_token(self) -> None:
        with self._lock:
            self._token = None
            self._token_exp = 0.0

    def tenant_token(self) -> str:
        """`tenant_access_token` —— 缓存到过期前（飞书给 expire 秒，提前两成换新的）。"""
        with self._lock:
            now = time.monotonic()
            if self._token and now < self._token_exp:
                return self._token
            try:
                resp = self._http.post(
                    f"{self.base}/open-apis/auth/v3/tenant_access_token/internal",
                    json={"app_id": self.app_id, "app_secret": self.app_secret},
                    timeout=self._timeout,
                )
            except httpx.HTTPError as e:
                raise FeishuError(f"tenant_access_token 网络错误：{e}", kind="retryable") from e
            if resp.status_code >= 500:
                raise FeishuError(f"tenant_access_token 飞书 {resp.status_code}", kind="retryable")
            try:
                data = resp.json()
            except ValueError as e:
                raise FeishuError(f"tenant_access_token 回了非 JSON（HTTP {resp.status_code}）") from e
            code = data.get("code")
            if code != CODE_OK:
                msg = str(data.get("msg") or "")
                if code == CODE_RATE_LIMITED:
                    raise FeishuError(f"飞书限流（{code}）：{msg}", kind="retryable", code=code)
                raise FeishuError(
                    f"飞书拒了 app 凭据（{code}）：{msg} —— 去开放平台核对 App ID / App Secret，"
                    "并把自建应用的「启用」开关打开",
                    kind="not_ready",
                    need="reauth",
                    code=code,
                )
            token = data.get("tenant_access_token")
            if not token:
                raise FeishuError("飞书回了 code=0 但没有 tenant_access_token", kind="retryable")
            try:
                expire = int(data.get("expire") or 7200)
            except (TypeError, ValueError):
                expire = 7200
            self._token = str(token)
            self._token_exp = now + max(60.0, expire * 0.8)
            return self._token

    # ───────────────────────── 底层 ─────────────────────────

    @staticmethod
    def _error_from(code: Any, msg: str, what: str) -> FeishuError:
        if code == CODE_RATE_LIMITED:
            return FeishuError(f"{what} 限流（{code}）：{msg}", kind="retryable", code=code)
        if code == CODE_TOKEN_INVALID:
            return FeishuError(
                f"{what} token 无效（{code}）：{msg} —— app 凭据可能被撤了",
                kind="not_ready",
                need="reauth",
                code=code,
            )
        return FeishuError(f"{what} 被拒（{code}）：{msg}", kind="fatal", code=code)

    def _parse(self, what: str, resp: httpx.Response) -> dict[str, Any]:
        if resp.status_code >= 500:
            raise FeishuError(f"{what} 飞书 {resp.status_code}：{resp.text[:200]}", kind="retryable")
        if resp.status_code == 429:
            raise FeishuError(f"{what} 飞书 429 限流", kind="retryable")
        try:
            data = resp.json()
        except ValueError as e:
            raise FeishuError(f"{what} 回了非 JSON（HTTP {resp.status_code}）") from e
        if not isinstance(data, dict):
            raise FeishuError(f"{what} 回了非对象的 JSON")
        code = data.get("code")
        if code == CODE_OK:
            return data
        raise self._error_from(code, str(data.get("msg") or ""), what)

    def _api(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """带 `Authorization` 的一次调用。99991663 ⇒ 刷 token 重试一次（且只一次）。"""
        for attempt in (0, 1):
            token = self.tenant_token()
            try:
                resp = self._http.request(
                    method,
                    f"{self.base}{path}",
                    params=params,
                    json=body,
                    data=data,
                    files=files,
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=timeout or self._timeout,
                )
            except httpx.HTTPError as e:
                raise FeishuError(f"{path} 网络错误：{e}", kind="retryable") from e
            try:
                return self._parse(path, resp)
            except FeishuError as e:
                if e.code == CODE_TOKEN_INVALID and attempt == 0:
                    self.invalidate_token()
                    continue
                raise
        raise FeishuError(
            f"{path} token 重试之后仍然失败", kind="not_ready", need="reauth"
        )  # pragma: no cover

    # ───────────────────────── 读 ─────────────────────────

    def bot_info(self) -> dict[str, Any]:
        """`bot/v3/info` —— `app_name` / `open_id`（identity 从这儿现算）。"""
        data = self._api("GET", "/open-apis/bot/v3/info")
        bot = data.get("bot")
        return bot if isinstance(bot, dict) else {}

    def download_resource(
        self,
        message_id: str,
        file_key: str,
        *,
        resource_type: str = "file",
    ) -> tuple[bytes, str | None]:
        """`im/v1/messages/<mid>/resources/<key>?type=image|file` → (字节, content-type)。"""
        path = f"/open-apis/im/v1/messages/{message_id}/resources/{file_key}"
        for attempt in (0, 1):
            token = self.tenant_token()
            try:
                resp = self._http.get(
                    f"{self.base}{path}",
                    params={"type": resource_type},
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=self._timeout,
                )
            except httpx.HTTPError as e:
                raise FeishuError(f"下载资源 {file_key} 网络错误：{e}", kind="retryable") from e

            ctype = resp.headers.get("content-type")
            if resp.status_code == 200 and "application/json" not in (ctype or "").lower():
                return resp.content, ctype

            # 错误：飞书一般回 JSON（HTTP 4xx）
            try:
                payload = resp.json()
            except ValueError as e:
                raise FeishuError(
                    f"下载资源 {file_key} 失败（HTTP {resp.status_code}）", kind="retryable"
                ) from e
            code = payload.get("code") if isinstance(payload, dict) else None
            if code == CODE_TOKEN_INVALID and attempt == 0:
                self.invalidate_token()
                continue
            msg = str(payload.get("msg") or "") if isinstance(payload, dict) else ""
            raise self._error_from(code, msg, f"下载资源 {file_key}")
        raise FeishuError(f"下载资源 {file_key} token 重试之后仍然失败", kind="not_ready", need="reauth")

    # ───────────────────────── 写 ─────────────────────────

    def send_message(
        self,
        chat_id: str,
        *,
        msg_type: str = "text",
        content: dict[str, Any] | None = None,
        reply_to_message_id: str | None = None,
    ) -> dict[str, Any]:
        """发一条消息 → 飞书 `data`（含 `message_id` / `create_time`）。

        `reply_to_message_id` 给了就走 reply 端点（回到同一条消息所在的会话）。
        """
        body: dict[str, Any] = {
            "msg_type": msg_type,
            "content": json.dumps(content or {}, ensure_ascii=False),
        }
        if reply_to_message_id:
            data = self._api("POST", f"/open-apis/im/v1/messages/{reply_to_message_id}/reply", body=body)
        else:
            data = self._api(
                "POST",
                "/open-apis/im/v1/messages",
                params={"receive_id_type": "chat_id"},
                body={**body, "receive_id": chat_id},
            )
        out = data.get("data")
        return out if isinstance(out, dict) else {}

    def send_text(
        self,
        chat_id: str,
        text: str,
        *,
        reply_to_message_id: str | None = None,
    ) -> dict[str, Any]:
        return self.send_message(
            chat_id,
            msg_type="text",
            content={"text": text},
            reply_to_message_id=reply_to_message_id,
        )

    def upload_image(self, path: str) -> str:
        """`im/v1/images`（image_type=message）→ image_key。"""
        name = os.path.basename(path)
        with open(path, "rb") as fh:
            data = self._api(
                "POST",
                "/open-apis/im/v1/images",
                data={"image_type": "message"},
                files={"image": (name, fh)},
                timeout=120.0,
            )
        key = (data.get("data") or {}).get("image_key")
        if not key:
            raise FeishuError("上传图片回了 code=0 但没有 image_key", kind="fatal")
        return str(key)

    def upload_file(self, path: str, *, file_name: str | None = None) -> str:
        """`im/v1/files`（file_type=stream）→ file_key。"""
        name = file_name or os.path.basename(path)
        with open(path, "rb") as fh:
            data = self._api(
                "POST",
                "/open-apis/im/v1/files",
                data={"file_type": "stream", "file_name": name},
                files={"file": (name, fh)},
                timeout=120.0,
            )
        key = (data.get("data") or {}).get("file_key")
        if not key:
            raise FeishuError("上传文件回了 code=0 但没有 file_key", kind="fatal")
        return str(key)
