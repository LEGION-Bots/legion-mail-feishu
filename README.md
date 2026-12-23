# legion-mail-feishu

**Connect a Feishu (Lark) self-built app to legion as a mail channel — over MCP.**

English | [中文](README.zh-CN.md)

[![Install in legion](https://img.shields.io/badge/Install%20in%20legion-blue)](legion://mcp/install?json=%7B%22mcpServers%22%3A%7B%22feishu%22%3A%7B%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22legion-mail-feishu%22%5D%2C%22env%22%3A%7B%22FEISHU_APP_ID%22%3A%22cli_xxx%22%2C%22FEISHU_APP_SECRET%22%3A%22your-app-secret%22%7D%7D%7D%7D)

`legion-mail-feishu` is a small MCP server (stdio). Installed in legion's MCP settings with a Feishu
self-built app's App ID / App Secret, it shows up in legion as a `feishu` channel: messages people
send to your bot arrive as incoming mail, and replies go back out through the same app.

It needs **no changes to legion itself**: it implements the four fixed tools legion expects from any
mail-channel MCP server — `mail_status`, `mail_identity`, `mail_poll`, `mail_send`.

## What is legion?

legion is an agent platform. Its mail system exchanges messages with the outside world through
*channels*, and a channel can be an MCP server offering four tools with fixed names. This package is
such a server for Feishu. The contract itself — the four tool names and the guarantees listed
below — lives in the legion repository at `docs/plans/1229-mcp-mail-channel.md`.

## Install

You need [uv](https://docs.astral.sh/uv/) on the machine. The first start downloads the package.

### 1. Create a Feishu self-built app

On [open.feishu.cn](https://open.feishu.cn/) → developer console → **创建企业自建应用**. In
**凭证与基础信息** copy the **App ID** (`cli_...`) and **App Secret**.

Then, on the app's page:

1. **应用能力 → 添加应用能力 → 机器人** — required to receive and send messages.
2. **权限管理 → 应用身份权限** — add these four:
   - `im:message.p2p_msg:readonly` (receive direct messages)
   - `im:message.group_at_msg:readonly` (receive group messages that @ the bot)
   - `im:message:send_as_bot` (send messages as the bot)
   - `im:resource` (upload / download images and files)
3. **事件与回调 → 事件配置** — set the subscription mode to **使用长连接接收事件** (WebSocket
   long connection; no public URL needed), then add the event **接收消息 `im.message.receive_v1`**.

   > Feishu requires a live long connection before it lets you save this mode. Start the server
   > (step 3 below) first, keep it running, then save the subscription mode in the console.

4. **应用发布 → 版本管理与发布** — create a version and publish it. Permissions and events only
   take effect after the version is published (a private/self-built app in your own tenant
   normally does not need an admin review).

### 2. Add the MCP server

Generic JSON form:

```json
{
  "mcpServers": {
    "feishu": {
      "command": "uvx",
      "args": ["legion-mail-feishu"],
      "env": {
        "FEISHU_APP_ID": "cli_xxx",
        "FEISHU_APP_SECRET": "your-app-secret"
      }
    }
  }
}
```

In legion's MCP panel, install with the same three fields: command `uvx`, argument
`legion-mail-feishu`, environment `FEISHU_APP_ID=...` and `FEISHU_APP_SECRET=...`. To keep the
secret out of the config file, put it in a secrets file (one line, the value only) and reference it
as `FEISHU_APP_SECRET=${secret:feishu_app_secret}` — the same way legion's other private MCP
servers are configured.

### 3. Start it and talk to the bot

Run `FEISHU_APP_ID=cli_... FEISHU_APP_SECRET=... uvx legion-mail-feishu` once — this opens the long
connection, so you can save the event subscription mode in step 1.3.

After the server is running, find the bot in Feishu (search the app name), send it a message. It
should show up in legion as incoming mail from `<chat_id>@feishu.local`, and a reply from legion
should arrive in the same chat.

> The App Secret is your app's password: it belongs in the MCP server's environment, never in tool
> arguments. If it leaks, reset it in the developer console (凭证与基础信息 → App Secret → 重置)
> and update the environment.

### Configuration

| Environment variable | Required | Meaning |
|---|---|---|
| `FEISHU_APP_ID` | yes | App ID of the self-built app (`cli_...`). |
| `FEISHU_APP_SECRET` | yes | App Secret of the self-built app. |
| `LEGION_MAIL_FEISHU_STATE` | no | Path of the state file (local queue, cursor, send receipts). Default `~/.legion-mail-feishu/state.json`. |
| `LEGION_MAIL_FEISHU_API_BASE` | no | Override for `https://open.feishu.cn`; only used by tests (points at a local stub). |

## The four tools

| Tool | Arguments | Returns |
|---|---|---|
| `mail_status` | none | `{"ready", "channel", "detail", "need"?}` — can we send and receive right now? `channel` is always `"feishu"`. |
| `mail_identity` | none | `{"identity"}` — the stable account id, `bot<open_id>` (from `bot/v3/info`). |
| `mail_poll` | `{"cursor"}` (`""` the first time) | `{"items": [InboundItem, ...], "next_cursor"}` |
| `mail_send` | `{"message_id", "to", "subject"?, "text"?, "reply_to_ext"?, "attachments"?}` | `{"external_id", "sent_at"}` — the delivery receipt |

On success, `content[0].text` is the JSON shown above. On failure, the tool returns
`isError: true` and `content[0].text` is `{"kind": "not_ready" | "retryable" | "fatal", "detail", "need"?}`.

`mail_status.ready` is true only when **both** hold: the app credentials work (a
`tenant_access_token` can be obtained and `bot/v3/info` answers), **and** the WebSocket long
connection is online. If credentials are fine but the connection is down, it reports
`ready: false` with `need: "config"` and the last connection error in `detail`.

### Inbound item

```json
{
  "external_id": "fs:oc_9f3a...:om_dc13264520392913993dd051dba21dcf",
  "from": "oc_9f3a...@feishu.local",
  "from_name": null,
  "subject": "",
  "text": "hello",
  "timestamp": "2026-12-22T05:46:05Z",
  "reply_to": null,
  "attachments": [
    {
      "external_ref": "img_v3_02a1...",
      "bytes": {"kind": "base64", "data": "..."},
      "filename": null,
      "mime": "image/png",
      "transcript": null
    }
  ],
  "raw": {"...": "the original Feishu message object"}
}
```

An attachment whose bytes could not be fetched (too large, download failed) is still listed, as
`"bytes": {"kind": "unavailable", "reason": "...", "upstream": {"file_key": "..."}}` — the whole
message is never dropped because one file failed.

Message types: `text` and `post` (rich text) are flattened into `text`; `image`, `file`, `audio`,
`media` and `sticker` become attachments (with empty `text`).

### Sending

- `to` must be `<chat_id>@feishu.local` — the local part is the **chat** (`oc_...`), not a user
  `open_id`. Talking in a group goes back to that group; a direct chat goes back to that direct chat.
- `reply_to_ext` is a Feishu `message_id` (`om_...`), not a full `external_id`. It sends the
  message as a reply to that message (`im/v1/messages/<id>/reply`).
- `attachments` is a list of `{"path": "/abs/path", "name": "optional filename"}`. Files must exist
  on the machine running the server. Images (`.png` `.jpg` `.jpeg` `.gif` `.webp` `.bmp`) are
  uploaded with `im/v1/images` and sent as image messages; everything else is uploaded with
  `im/v1/files` and sent as file messages.
- If both `text` and `attachments` are given, the text goes first as one message, then one message
  per attachment. The receipt (`external_id`, `sent_at`) points at the first message sent.
- The result is **idempotent per `message_id`**: sending the same `message_id` again returns the
  stored receipt and does not call Feishu.

## Addresses and ids

| Thing | Shape |
|---|---|
| Inbound `from` | `<chat_id>@feishu.local` |
| `external_id` (inbound and outbound receipt) | `fs:<chat_id>:<message_id>` |
| `mail_identity` | `bot<open_id>` (e.g. `botou_c3b907...`) — the bot's open id from `bot/v3/info` |

## How it works

```
Feishu open platform
   │  WebSocket long connection (lark_oapi ws client) — a background thread inside the server
   ▼
im.message.receive_v1 event → inbound item (attachments downloaded right away)
   │  deduplicated on message_id
   ▼
state.json: local queue (items numbered with seq = 1, 2, 3 …) + seen ids + send receipts
   │
   │  mail_poll(cursor)  — pure memory + file, never touches the network
   ▼
legion — stores items, deduplicating on (channel, external_id)
   │
   │  next call passes back the cursor it has stored
   ▼
queue prunes everything with seq <= cursor
```

### Why the cursor is a local number

The cursor is **not** any Feishu id. It is the `seq` of the last item you have stored locally, as a
decimal string.

- The long connection receives events and writes them to the local queue first. If legion crashes
  or restarts, calling `mail_poll` with the same cursor replays the same items.
- `mail_poll` never deletes anything. Only when legion passes back a cursor — meaning "I have this
  stored" — are items at or below that cursor pruned.
- `mail_poll` returns at most 50 items per call; `next_cursor` is the seq of the last item of that
  batch (so a truncated batch continues from where it stopped).
- If the queue is empty it answers immediately with `{"items": [], "next_cursor": <unchanged>}` —
  it never blocks waiting for new mail.

### State file

`~/.legion-mail-feishu/state.json` (override with `LEGION_MAIL_FEISHU_STATE`):

| Field | Meaning |
|---|---|
| `next_seq` | Last seq handed to a queued item |
| `queue` | Items not yet confirmed stored by legion |
| `sent` | `message_id → {external_id, sent_at}` receipts (last 2000 kept) |
| `seen` | Recently received Feishu `message_id`s (last 2000 kept; guards against redelivery) |
| `last_error` | Last connection / ingest error, `null` when healthy |

Written atomically (temp file + rename). A corrupt file is moved aside to `state.json.corrupt`
rather than being silently treated as empty.

### Error mapping

| Feishu reply | `kind` | `need` |
|---|---|---|
| token request rejected (e.g. `10014 app secret invalid`) | `not_ready` | `reauth` |
| `99991663` invalid token — after one refresh retry | `not_ready` | `reauth` |
| `99991400` frequency limit / HTTP 429 / 5xx / network error / timeout | `retryable` | — |
| other non-zero `code` (`230001` bad receive_id, `99991672` no permission, …) | `fatal` | — |

Anything unrecognised becomes `fatal` (never silently `retryable`). If `FEISHU_APP_ID` /
`FEISHU_APP_SECRET` is missing, `mail_status` reports `ready: false` with `need: "config"`, and
`mail_poll` / `mail_send` answer `not_ready`.

## Known limitations

- **`subject` is ignored** — Feishu messages have no subject concept.
- **`from_name` is always `null`** — the `im.message.receive_v1` event carries sender ids only, not
  the display name (that needs a contact API call and an extra permission).
- **Group chats only deliver messages that @ the bot** — unless you additionally grant broader
  group-message permissions, Feishu only pushes `im.message.receive_v1` for @-mentions in groups.
- **Outgoing multi-part sends are at-least-once** — one logical message is a text message plus N
  attachment messages sent one after another. If the server dies midway, the already-sent parts may
  be sent again on retry. Plain text messages are strictly idempotent.
- **Incoming attachments are fetched at poll time** and capped at 4 MiB of base64 per inbound item.
  Over the cap, or a failed download, marks that attachment `unavailable` (never the whole message).
- **Only `im.message.receive_v1` events are used** — other event types are ignored.
- **One long connection per app**: Feishu does not error out when a second client connects with the
  same app — it load-balances events between them. Run one server process per app.

## Development

```bash
uv sync --dev
uv run pytest -q            # unit tests + a real-HTTP stub e2e
FEISHU_APP_ID=cli_xxx FEISHU_APP_SECRET=... uv run legion-mail-feishu   # run the stdio MCP server
```

Source layout:

| File | Responsibility |
|---|---|
| `src/legion_mail_feishu/server.py` | The four tools, argument validation, MCP wiring |
| `src/legion_mail_feishu/poller.py` | Long-connection thread, event → inbound item, attachment download |
| `src/legion_mail_feishu/store.py` | `state.json`: queue, cursor, send receipt table, seen ids |
| `src/legion_mail_feishu/feishu.py` | Minimal Feishu Open API client and error classification |
| `src/legion_mail_feishu/__main__.py` | Entry point: start long connection, run the stdio MCP server |
| `tests/` | Unit tests, plus `tests/test_e2e_stub.py` (real HTTP against a local fake Feishu API) |

## Publishing (PyPI)

The version number has **one source of truth: `pyproject.toml`**. Bump it with `uv version`
(which updates `uv.lock` too — do not edit by hand):

```bash
uv version 0.2.0
git commit -am "chore: 0.2.0" && git push
git tag v0.2.0 && git push origin v0.2.0
```

Two workflows handle the rest:

| Workflow | Trigger | What it does |
|---|---|---|
| `release.yaml` | push tag `v*` (and manual `workflow_dispatch`) | tests → build → `uv publish --dry-run`, **does not publish** |
| `publish.yaml` | Gitea release `published` (the only trigger) | version gate → build → `uv publish` |

Order: **push the tag (dry run goes green) → create and publish a Gitea release → the package is
published**. `publish.yaml` has a hard gate: the release tag (without the leading `v`) must equal
the version in `pyproject.toml`, or the job fails before building. Version numbers on PyPI cannot be
taken back, so a typo must never reach a publish.

Credential: organization secret `PIPY_TOKEN`.

## License

MIT — see [LICENSE](LICENSE).
