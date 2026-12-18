# 01-outreach

`01-outreach` 是 codync-diy 的 L4/L5 传输层扩展（1.0.0，核心已冻结），供 Codync bot 在宿主之外跨会话通信：

- 把工作单投进目标 bot 的私聊，并由回传定时器把结果带回派活者；
- 把触发语投进群聊并唤醒指定成员，在群内用自己的话回答；
- 内置群聊冷却、刷屏、成环、循环派发等安全护栏。

它不修改宿主源码，只读访问本地 SQLite，并调用 `127.0.0.1:19222` 本地 API。

## 安装与自检

在仓库根目录执行统一安装脚本：

```bash
bash install-codync-diy.sh
python3 ~/.local/bin/codync-outreach-mcp.py --preflight
```

安装脚本会把 `codync_outreach` 写入 Antigravity CLI 的 `~/.gemini/config/mcp_config.json`，注册 systemd `--user` 回传定时器；Claude Code 项目由根安装脚本的 `--claude-project` 或现有 bot 工作区自动注册。

完整说明见 [USAGE.md](USAGE.md)；仓库总览、分层关系与兼容信息见[根 README](../../README.md)。
