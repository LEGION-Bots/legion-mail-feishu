"""legion-mail-feishu —— 飞书（Lark）自建应用作为 legion 的一条 MCP 投递通道。

契约：`legion` 仓 `docs/plans/1229-mcp-mail-channel.md`（#1229）。
启动：`legion-mail-feishu`（stdio MCP server）。
凭据：环境变量 `FEISHU_APP_ID` / `FEISHU_APP_SECRET`（MCP 配置里填，不进工具参数）。
状态：默认 `~/.legion-mail-feishu/state.json`，可用 `LEGION_MAIL_FEISHU_STATE` 改。
"""

from .server import CHANNEL, App, app_from_env, build_server

__all__ = ["CHANNEL", "App", "build_server", "app_from_env"]
