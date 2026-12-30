# outreach (RETIRED / ARCHIVED 2026-12-30)

> **RETIRED / ARCHIVED 2026-12-30 — DO NOT patch or reinstall into production.**
> Codync host 2.66.1 provides native `send_message` + `rounds` +
> `publish_artifact`; `outreach` is kept only as archived historical code and
> documentation. The root installer skips the outreach installer and
> `codync_outreach` Claude Code MCP registration by default; the legacy installer
> path runs only with the explicit `--enable-retired-outreach` flag. Active
> `codync-diy sync/check/doctor` paths no longer read, write, or invoke
> outreach, and `codync-outreach-deliver.timer` is expected to be inactive
> (doctor reports it retired/skipped).

`outreach` 是 codync-diy 的历史 L4/L5 传输层扩展（1.0.0，核心已冻结），供 Codync bot 在宿主之外跨会话通信：

- 把工作单投进目标 bot 的私聊，并由回传定时器把结果带回派活者；
- 把触发语投进群聊并唤醒指定成员，在群内用自己的话回答；
- 内置群聊冷却、刷屏、成环、循环派发等安全护栏。

它不修改宿主源码，只读访问本地 SQLite，并调用 `127.0.0.1:19222` 本地 API。

## 安装与自检（legacy，需显式启用）

在仓库根目录执行统一安装脚本：

```bash
# 默认：跳过已退役的 outreach 安装与 codync_outreach 注册
bash install-codync-diy.sh

# legacy（仅临时审计/迁移需要，不要用于生产）：
bash install-codync-diy.sh --enable-retired-outreach
python3 ~/.local/bin/codync-outreach-mcp.py --preflight
```

安装脚本默认不运行 outreach，也不修改 `~/.claude.json`。仅在
`--enable-retired-outreach` 下才会运行旧的 outreach 安装器，并把
`codync_outreach` 写入 Antigravity CLI 的 `~/.gemini/config/mcp_config.json`
及已配置的 Claude Code 项目；`--skip-outreach` 仅作为已废弃的 no-op 接受。

完整说明见 [USAGE.md](USAGE.md)；仓库总览、分层关系与兼容信息见[根 README](../../README.md)。
