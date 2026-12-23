# legion-mail-feishu

**把飞书（Lark）自建应用接成 legion 的一条邮件通道 —— 走 MCP。**

[English](README.md) | 中文

[![在 legion 中安装](https://img.shields.io/badge/%E5%9C%A8%20legion%20%E4%B8%AD%E5%AE%89%E8%A3%85-blue)](legion://mcp/install?json=%7B%22mcpServers%22%3A%7B%22feishu%22%3A%7B%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22legion-mail-feishu%22%5D%2C%22env%22%3A%7B%22FEISHU_APP_ID%22%3A%22cli_xxx%22%2C%22FEISHU_APP_SECRET%22%3A%22your-app-secret%22%7D%7D%7D%7D)

`legion-mail-feishu` 是一个很小的 MCP server（stdio）。在 legion 的 MCP 设置里装它、填上飞书自建应用的
App ID 和 App Secret，它就以 `feishu` 这条通道出现在 legion 里：别人发给机器人的消息变成来信，回复从同一个
应用发回去。

它对 **legion 本体零改动**：实现的是 legion 对任何邮件通道 MCP server 要求的四个固定工具 —
`mail_status`、`mail_identity`、`mail_poll`、`mail_send`。

## legion 是什么

legion 是一个 agent 平台。它的邮件系统通过*通道*和外面换信，而一条通道可以是一个只提供四个固定名字工具的
MCP server。这个包就是飞书的那一条。契约本身（四个工具名 + 下面那几条保证）在 legion 仓库的
`docs/plans/1229-mcp-mail-channel.md`。

## 安装

机器上要有 [uv](https://docs.astral.sh/uv/)。第一次启动会下载这个包。

### 1. 建一个飞书自建应用

到 [open.feishu.cn](https://open.feishu.cn/) 开发者后台 → **创建企业自建应用**。在**凭证与基础信息**里
抄下 **App ID**（`cli_...`）和 **App Secret**。

然后在应用页面里做四件事：

1. **应用能力 → 添加应用能力 → 机器人** —— 收发消息都必须先开这个能力。
2. **权限管理 → 应用身份权限** —— 加这四条：
   - `im:message.p2p_msg:readonly`（接收单聊消息）
   - `im:message.group_at_msg:readonly`（接收群聊中 @ 机器人的消息）
   - `im:message:send_as_bot`（以应用的身份发消息）
   - `im:resource`（上传 / 下载图片和文件）
3. **事件与回调 → 事件配置** —— 订阅方式选 **使用长连接接收事件**（WebSocket 长连接，不需要公网地址），
   再添加事件 **接收消息 `im.message.receive_v1`**。

   > 飞书要求**先有一条活着的长连接**才让保存这个订阅方式。所以先把下面的 server 跑起来
   > （第 3 步），保持运行，再回后台保存订阅方式。

4. **应用发布 → 版本管理与发布** —— 创建一个版本并发布。权限和事件订阅**发布之后才生效**
   （企业自建应用在同一租户内一般不需要管理员审核）。

### 2. 装上这个 MCP server

通用 JSON 形态：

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

在 legion 的 MCP 面板里用同样三个字段安装：命令 `uvx`、参数 `legion-mail-feishu`、环境变量
`FEISHU_APP_ID=...` 和 `FEISHU_APP_SECRET=...`。不想把 secret 写进配置文件，就把值单行放进 secrets 文件，
用 `FEISHU_APP_SECRET=${secret:feishu_app_secret}` 引用 —— 跟 legion 其他私人 MCP server 一个写法。

### 3. 启动并跟机器人说话

先跑一次 `FEISHU_APP_ID=cli_... FEISHU_APP_SECRET=... uvx legion-mail-feishu` —— 它会长连接上线，
这时才能回第 1 步的第 3 条去保存事件订阅方式。

server 跑起来之后，在飞书里搜这个应用名、给机器人发一条消息。它应该以来自 `<chat_id>@feishu.local` 的来信
出现在 legion 里，legion 的回复应该回到同一个会话。

> App Secret 是你这个应用的密码：它属于 MCP server 的环境变量，永远不进工具参数。泄露了就去开发者后台
> （凭证与基础信息 → App Secret → 重置）重换一个，再改环境变量。

### 配置项

| 环境变量 | 必填 | 含义 |
|---|---|---|
| `FEISHU_APP_ID` | 是 | 自建应用的 App ID（`cli_...`）。 |
| `FEISHU_APP_SECRET` | 是 | 自建应用的 App Secret。 |
| `LEGION_MAIL_FEISHU_STATE` | 否 | 状态文件路径（本地队列、游标、发送回执）。默认 `~/.legion-mail-feishu/state.json`。 |
| `LEGION_MAIL_FEISHU_API_BASE` | 否 | 覆盖 `https://open.feishu.cn`；只给测试用（指向本地 stub）。 |

## 四个工具

| 工具 | 入参 | 返回 |
|---|---|---|
| `mail_status` | 无 | `{"ready", "channel", "detail", "need"?}` —— 此刻能不能收发？`channel` 恒为 `"feishu"`。 |
| `mail_identity` | 无 | `{"identity"}` —— 上游账号的稳定标识，`bot<open_id>`（从 `bot/v3/info` 现算）。 |
| `mail_poll` | `{"cursor"}`（第一次是 `""`） | `{"items": [InboundItem, ...], "next_cursor"}` |
| `mail_send` | `{"message_id", "to", "subject"?, "text"?, "reply_to_ext"?, "attachments"?}` | `{"external_id", "sent_at"}` —— 投递回执 |

成功时 `content[0].text` 就是上面那段 JSON；失败时工具返回 `isError: true`，`content[0].text` 是
`{"kind": "not_ready" | "retryable" | "fatal", "detail", "need"?}`。

`mail_status.ready` 为 true 要**同时**满足两件事：应用凭据可用（拿得到 `tenant_access_token`，且
`bot/v3/info` 答得上来），**并且** WebSocket 长连接在线。凭据没问题但长连接断了时，它报
`ready: false`、`need: "config"`，`detail` 里是最近一次连接错误。

### 入站 item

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
  "raw": {"...": "飞书原始 message 对象"}
}
```

拿不到字节的附件（太大、下载失败）照样列出来，写成
`"bytes": {"kind": "unavailable", "reason": "...", "upstream": {"file_key": "..."}}` —— 一个文件失败
永远不整条丢弃。

消息类型：`text` 和 `post`（富文本）拍平成 `text`；`image`、`file`、`audio`、`media`、`sticker`
变成附件（`text` 为空）。

### 发送

- `to` 必须是 `<chat_id>@feishu.local` —— local 部分是**会话**（`oc_...`），不是用户的 `open_id`。
  群里说话就回到那个群，单聊就回到那个单聊。
- `reply_to_ext` 是飞书的 `message_id`（`om_...`），不是整条 `external_id`。给了就走回复端点
  （`im/v1/messages/<id>/reply`）。
- `attachments` 是 `{"path": "/abs/path", "name": "可选显示名"}` 的列表。文件必须在跑 server 的这台
  机器上存在。图片（`.png` `.jpg` `.jpeg` `.gif` `.webp` `.bmp`）走 `im/v1/images` 上传、发成图片
  消息；其余走 `im/v1/files` 上传、发成文件消息。
- `text` 和 `attachments` 同时给时：先发一条文字消息，再每个附件一条消息。回执（`external_id`、
  `sent_at`）指向**发出去的第一条**。
- 结果是**按 `message_id` 幂等的**：同一个 `message_id` 再发一次，回存储的回执，不再调飞书。

## 地址与 id

| 东西 | 形状 |
|---|---|
| 入站 `from` | `<chat_id>@feishu.local` |
| `external_id`（入站与出站回执） | `fs:<chat_id>:<message_id>` |
| `mail_identity` | `bot<open_id>`（如 `botou_c3b907...`）—— `bot/v3/info` 拿到的机器人 open id |

## 怎么工作的

```
飞书开放平台
   │  WebSocket 长连接（lark_oapi ws client）—— server 进程里的一个后台线程
   ▼
im.message.receive_v1 事件 → 入站 item（附件当场下载）
   │  按 message_id 去重
   ▼
state.json：本地队列（seq = 1, 2, 3 …）+ 已见 message_id + 发送回执
   │
   │  mail_poll(cursor)  —— 纯内存 + 文件，不碰网络
   ▼
legion —— 落库，按 (channel, external_id) 去重
   │
   │  下一次调用把它已落库的位置作为 cursor 传回来
   ▼
队列清掉 seq <= cursor 的条目
```

### 为什么游标是本地序号

游标**不是**任何飞书 id，而是你本地已落库的最后一条的 `seq`（十进制字符串）。

- 长连接收到事件先写进本地队。legion 崩了 / 重启，拿同一个 cursor 调 `mail_poll` 还能重给同一批。
- `mail_poll` 从不删东西。只有 legion 把 cursor 传回来（意思是「这条我落库了」）才清掉 <= 它的条目。
- `mail_poll` 一次最多给 50 条；`next_cursor` 是这一批**末尾**的 seq（截断的那批就从断点续）。
- 队里没新东西就立刻回 `{"items": [], "next_cursor": <原样>}` —— 从不阻塞等新邮件。

### 状态文件

`~/.legion-mail-feishu/state.json`（用 `LEGION_MAIL_FEISHU_STATE` 改）：

| 字段 | 含义 |
|---|---|
| `next_seq` | 已放进队列的最后一条 seq |
| `queue` | legion 还没确认落库的条目 |
| `sent` | `message_id → {external_id, sent_at}` 回执（留最近 2000 条） |
| `seen` | 最近收过的飞书 `message_id`（留最近 2000 条；防重推） |
| `last_error` | 最近一次连接 / 收件错误，健康时为 `null` |

原子写（临时文件 + rename）。文件坏了就挪到 `state.json.corrupt` 留证，不静默当空状态。

### 错误映射

| 飞书回的 | `kind` | `need` |
|---|---|---|
| 取 token 被拒（如 `10014 app secret invalid`） | `not_ready` | `reauth` |
| `99991663` token 无效 —— 刷新重试一次之后还是不行 | `not_ready` | `reauth` |
| `99991400` 限流 / HTTP 429 / 5xx / 网络错 / 超时 | `retryable` | — |
| 其它非 0 的 `code`（`230001` receive_id 非法、`99991672` 没权限…） | `fatal` | — |

认不出来的一律 `fatal`（绝不悄悄当 `retryable`）。没填 `FEISHU_APP_ID` / `FEISHU_APP_SECRET` 时，
`mail_status` 报 `ready: false` + `need: "config"`，`mail_poll` / `mail_send` 回 `not_ready`。

## 已知限制

- **`subject` 被忽略** —— 飞书消息没有主题这个概念。
- **`from_name` 恒为 `null`** —— `im.message.receive_v1` 事件里只有发送者 id，没有显示名（要显示名得
  另调 contact 接口 + 多一个权限）。
- **群里只有 @ 机器人的消息才会来** —— 除非另外申请更宽的群消息权限，飞书默认只推群里的 @ 事件。
- **出站多条消息是 at-least-once** —— 一条逻辑消息 = 一条文字 + N 条附件消息，逐条发。server 中途死了，
  重试时已经发出去的那几条可能重发。纯文字消息严格幂等。
- **入站附件在 poll 那一刻下载**，单条 item 的 base64 总量上限 4 MiB。超了或下载失败，该附件标
  `unavailable`（永远不整条丢弃）。
- **只消费 `im.message.receive_v1` 事件** —— 其它事件类型忽略。
- **一个应用一条长连接**：飞书不会因为第二个客户端连上同一个应用而报错，它会在多个连接之间分摊事件。
  所以一个 app 只跑一个 server 进程。

## 开发

```bash
uv sync --dev
uv run pytest -q            # 单测 + 真 HTTP 的 stub e2e
FEISHU_APP_ID=cli_xxx FEISHU_APP_SECRET=... uv run legion-mail-feishu   # 跑 stdio MCP server
```

源码布局：

| 文件 | 职责 |
|---|---|
| `src/legion_mail_feishu/server.py` | 四个工具、入参校验、MCP 接线 |
| `src/legion_mail_feishu/poller.py` | 长连接线程、事件 → 入站 item、附件下载 |
| `src/legion_mail_feishu/store.py` | `state.json`：队列、游标、发送回执表、已见 id |
| `src/legion_mail_feishu/feishu.py` | 最小的飞书开放平台客户端与错误分类 |
| `src/legion_mail_feishu/__main__.py` | 入口：起长连接、跑 stdio MCP server |
| `tests/` | 单测，外加 `tests/test_e2e_stub.py`（对本地假飞书 API 的真 HTTP） |

## 发布（PyPI）

版本号**只有一个真源：`pyproject.toml`**。用 `uv version` 升（它会把 `uv.lock` 一起改 —— 别手改）：

```bash
uv version 0.2.0
git commit -am "chore: 0.2.0" && git push
git tag v0.2.0 && git push origin v0.2.0
```

剩下交给两条 workflow：

| workflow | 触发 | 干什么 |
|---|---|---|
| `release.yaml` | 推 tag `v*`（以及手工 `workflow_dispatch`） | 测试 → 构建 → `uv publish --dry-run`，**不发布** |
| `publish.yaml` | Gitea release `published`（唯一触发） | 版本闸 → 构建 → `uv publish` |

顺序：**推 tag（预演绿）→ 在 Gitea 建 Release 并发布 → 包就上 PyPI 了**。`publish.yaml` 有一道硬闸：
Release 的 tag（去掉开头的 `v`）必须等于 `pyproject.toml` 里的版本，不等就红在构建之前。PyPI 上的版本号
收不回来，所以手滑绝不能走到发布那一步。

凭据：组织级 secret `PIPY_TOKEN`。

## 许可

MIT —— 见 [LICENSE](LICENSE)。
