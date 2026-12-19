# codync-diy

## 项目简介

codync-diy 是 Codync 的外部增强扩展集合，所有能力都运行在宿主之外，不修改 codync-host 宿主源码。本项目为社区维护的非官方项目，与 Codync 无隶属关系。

## 内置扩展一览

| 扩展 | 版本 | 解决什么 | 何时使用 |
|---|---|---|---|
| [`outreach`](extensions/outreach/README.md) | 1.0.0 | 跨 bot 通信：工作单投递与结果回传、群聊触发、群安全护栏 | bot 需要在私聊或群聊之间传递工作并回收结果时 |
| [`blackboard`](extensions/blackboard/README.md) | 0.1.0 | 基于共享黑板的开发协作状态机：确定性门禁与独立复验 | 中大型、高可靠要求的开发任务需要可验证交付流程时 |
| [`bpc.manage`](extensions/bpc.manage/README.md) | 0.1.0 | 常驻指令与规则编译器：配置/清单校验、确定性编译、漂移检查与 `updateBot` 下发 | 需要按统一配置生成、校验并发布 bot 常驻指令时 |

## 分层关系

`outreach` 位于 L4/L5 传输层，`blackboard` 位于 L7 协作执行层，`bpc.manage` 位于 L2 指令编译层；三者解耦，可独立使用，也可组合使用。

## 快速开始

前提：Linux + systemd `--user`，Python 3.12，正在运行的 `codync-host`，以及 `~/.codync/token` 和 `~/.codync/codync.db`。

```bash
git clone https://github.com/x1han/codync-diy.git
cd codync-diy
bash install-codync-diy.sh

# Antigravity CLI：上一步已自动把 codync_outreach 写入 ~/.gemini/config/mcp_config.json
# Claude Code：上一步已注册已有的 $CODYNC_HOME/bots/*/workspace；额外项目用：
bash install-codync-diy.sh --claude-project /path/to/workspace

python3 ~/.local/bin/codync-outreach-mcp.py --preflight
```

`--claude-project` 可重复；完整参数见 `bash install-codync-diy.sh --help`。`blackboard` 是库组件，不通过 MCP 注册，按[组件说明](extensions/blackboard/README.md)使用。

## 环境与兼容

- 运行时：Linux + systemd `--user`，Python 3.12（仅标准库），已测试 `codync-host 2.64.3`；详见 `compatibility.json`。
- `outreach` 只读访问本地 SQLite，并调用 `127.0.0.1:19222` 本地 API。
- `blackboard` 不依赖宿主运行时，需要 Python 标准库与 Git。
- `bpc.manage` 的 `validate`/`build` 与离线 `diff`（`--against`/`--left`/`--right`）只依赖 Python 3.12 标准库；`check-live`/`diff --live` 只读访问 `$CODYNC_HOME/codync.db` 与 `$CODYNC_HOME/token`；`apply` 仅通过宿主本地 `updateBot` API 下发，编译产物硬上限 3800 字符。

## 目录导航

- `extensions/outreach/` — outreach 扩展（[README](extensions/outreach/README.md) / [USAGE](extensions/outreach/USAGE.md)）
- `extensions/blackboard/` — blackboard 扩展（[README](extensions/blackboard/README.md)）
- `extensions/bpc.manage/` — bpc.manage 扩展（[README](extensions/bpc.manage/README.md) / [SPEC](extensions/bpc.manage/SPEC.md)）
- `install-codync-diy.sh`、`ops/register-claude-mcp.py` — 统一安装与 Claude Code 注册
- `registry.json`、`compatibility.json` — 组件注册表与兼容矩阵
- `CHANGELOG.md`、`HISTORY.md` — 版本与历史记录

MIT License
