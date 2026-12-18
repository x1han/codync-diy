# codync-diy

[中文](#中文) · [English](#english) · [兼容矩阵 / Compatibility](#兼容矩阵--compatibility-matrix) · [安装 / Install](#安装--install) · [仓库拓扑 / Topology](#仓库拓扑--topology)

Codync DIY 总装仓库 / umbrella assembly repo：把独立的小仓库通过 git submodule 组装成一个可安装、可复现、按 tag/SHA 锁定的整体。

Codync DIY umbrella repo: assembles independent small component repos as git submodules locked by tag and commit SHA, with one packaging/install layer and a compatibility matrix.

> **非官方项目 / Unofficial project**: 与 Codync / leepokai 没有关联，也未获其背书或支持。本仓库不包含任何密钥、token 或内部信息。

---

## 中文

### 仓库拓扑

本仓库采用“独立小仓库 + 总装仓 submodule 锁定”的结构，而不是单体大仓库：

| 仓库 | 角色 | 状态 |
|---|---|---|
| [`x1han/codync-outreach`](https://github.com/x1han/codync-outreach) | L4/L5 传输层（external MCP transport bridge） | **已冻结**（v1.0.0，`cfbd9cf`）；独立可用，核心代码不再变更 |
| [`x1han/agent-blackboard`](https://github.com/x1han/agent-blackboard) | L7 协作协议 / 黑板状态机与门禁 | **已发布 v0.1.0**；以 `modules/blackboard` submodule 接入 |
| `x1han/codync-diy` | 总装/umbrella 仓库（本仓库） | 负责 submodule 锁定、统一安装脚本、兼容矩阵、Claude Code MCP 注册 |

- 当前已锁定模块：`modules/outreach` → `x1han/codync-outreach` tag `v1.0.0`，commit `cfbd9cfb6e9d10132bbd6adfe93bf56ce335d6df`；`modules/blackboard` → `x1han/agent-blackboard` tag `v0.1.0`，commit `12df72109c788932e1dbc7d30991e3bfdeb927d4`。
- 子模块由 tag 与精确 SHA 双重锁定，见 `registry.json`。`outreach` 核心代码保持冻结；上游仓库只在 README 顶部加一行总装仓指针，不改变功能。
- 未来模块在 `registry.json` 的 `future_modules` 中登记；在独立仓库发布正式 tag 后再加入 submodule。`agent-blackboard` 是 Python 库/协议模块，不提供 MCP server，安装脚本不向其写入宿主配置；其测试与基准在 `modules/blackboard/` 内独立运行。
- 旧的 `D:\codex_home\projects\codync\scripts` 与 `D:\codex_home\projects\s2a-deploy\scripts` 仅为 5.0.0 时代历史快照，不从这里运行/部署。

### 兼容矩阵

见 `compatibility.json`（安装脚本会打印摘要，但不强制检查宿主版本；实际运行时检查由 outreach 安装器和 preflight 完成）：

| codync-host | 状态 | 验证日期 | 说明 |
|---|---|---|---|
| 2.64.3 | tested | 2026-12-18 | Linux + systemd --user；隔离测试群 live acceptance；Claude Code 后端在 codync-diy 之前需手动注册 MCP |

- 支持运行时：`Linux + systemd --user, Python 3 stdlib`。
- Claude Code 后端：本仓库的安装脚本自动把 `codync_outreach` 注册进 `~/.claude.json` 对应项目；Antigravity 后端由 outreach 安装器自动写入 `~/.gemini/config/mcp_config.json`。

### 安装

前置：Linux + systemd `--user`，Python 3（仅标准库），`codync-host` 正在运行，存在 `~/.codync/token` 与 `~/.codync/codync.db`。

```bash
git clone --recurse-submodules https://github.com/x1han/codync-diy.git
cd codync-diy
bash install-codync-diy.sh
```

已有 clone 时先同步子模块：

```bash
git submodule update --init --recursive
```

安装脚本行为：

1. 校验仓库根目录与 `modules/outreach/extensions/01-outreach/ops/install-codync-outreach-mcp.sh` 存在。
2. 从 `compatibility.json` 打印兼容矩阵摘要（不强制校验 `codync-host` 版本）。
3. 默认运行 outreach 安装器 `bash modules/outreach/extensions/01-outreach/ops/install-codync-outreach-mcp.sh`：
   - Antigravity CLI：自动注册 `codync_outreach` 到 `~/.gemini/config/mcp_config.json`，并安装最小 transport skill/rules 与 `codync-outreach-deliver.timer`。
4. 调用 `ops/register-claude-mcp.py`，在 `~/.claude.json` 中为以下 Claude Code 项目写入 `codync_outreach` stdio MCP 条目：
   - 所有显式 `--claude-project DIR`（可重复）；
   - 自动发现的 `$CODYNC_HOME/bots/*/workspace`（仅已存在目录；不会自动注册 `$HOME`）。
5. 打印摘要并退出。若没有任何 Claude Code 项目目录，会打印 warning 并退出 0。

常用参数：

```bash
bash install-codync-diy.sh --help
bash install-codync-diy.sh --allow-downgrade              # 允许从旧 5.0.0 安装迁移到 1.0.0
bash install-codync-diy.sh --claude-project /path/to/workspace
bash install-codync-diy.sh --skip-outreach                # 仅测试打包/Claude 注册层，跳过 outreach 安装器
```

环境变量：`PYTHON`（默认 `python3`）、`CODYNC_HOME`（默认 `$HOME/.codync`）、`CODYNC_PORT`（默认 `19222`）。

Claude Code 注册细节：

- 配置路径默认 `~/.claude.json`（可用 `--claude-json` 覆盖）。
- 项目 key 使用 `realpath` 规范化并去尾斜杠，和 Claude Code 存储形式一致。
- 修改已有文件前备份为 `~/.claude.json.bak.<UTC YYYYMMDDTHHMMSSZ>`；原子写入；保留所有无关字段；重复运行内容不变时不写文件也不新增备份。
- 只有当 `CODYNC_HOME` 非默认或 `CODYNC_PORT` 非 19222 时才写入对应 `env` 键。

安装后验证：

```bash
python3 ~/.local/bin/codync-outreach-mcp.py --preflight
```

### 开发与测试

```bash
python3 -m py_compile ops/register-claude-mcp.py tests/test_codync_diy.py
bash -n install-codync-diy.sh
python3 -m unittest discover -s tests -v
```

测试全部使用临时 `HOME` 与临时 `CODYNC_HOME`，不会触碰真实 `~/.claude.json` 或 systemd。CI 在 Ubuntu + Python 3.12 上运行编译、语法、测试与全仓 UTF-8 无 BOM / LF 扫描。

### 安全与边界

- 本仓库及其脚本不包含、不读取、不打印任何 token、私钥或内部节点口令。
- `outreach` 是独立冻结的 L4/L5 传输组件；总装仓只负责 submodule 锁定、安装编排和兼容矩阵，不修改其核心代码。
- `codync-outreach` 仍可单独使用；本仓库只是给多组件部署提供统一入口。

---

## English

### Topology

This is an umbrella repository, not a monorepo. Independent small repositories are pinned as git submodules by tag and exact commit SHA:

| Repo | Role | Status |
|---|---|---|
| [`x1han/codync-outreach`](https://github.com/x1han/codync-outreach) | L4/L5 transport layer (external MCP transport bridge) | **Frozen** (v1.0.0, `cfbd9cf`); standalone and unchanged |
| [`x1han/agent-blackboard`](https://github.com/x1han/agent-blackboard) | L7 collaboration protocol / blackboard state machine and gates | **Released v0.1.0**; pinned as `modules/blackboard` |
| `x1han/codync-diy` | Umbrella assembly repo (this repo) | Submodule pinning, unified installer, compatibility matrix, Claude Code MCP registration |

- Pinned now: `modules/outreach` → `x1han/codync-outreach` tag `v1.0.0`, commit `cfbd9cfb6e9d10132bbd6adfe93bf56ce335d6df`; `modules/blackboard` → `x1han/agent-blackboard` tag `v0.1.0`, commit `12df72109c788932e1dbc7d30991e3bfdeb927d4`.
- See `registry.json` for the machine-readable registry and schema description.
- The outreach core is frozen. Its own repo only gains a one-line README pointer to this umbrella repo. The blackboard module is a Python library/protocol module with no MCP server; the installer does not write host configuration for it.
- Historical copies under `codync/scripts` and `s2a-deploy/scripts` are 5.0.0-era snapshots and must not be run, edited, or deployed from.

### Compatibility

`compatibility.json` records the tested host matrix:

- `codync-host` 2.64.3: tested 2026-12-18 (Linux + systemd `--user`; live acceptance in an isolated test group; Claude Code backend bots needed manual MCP registration before codync-diy).
- Supported runtime: Linux + systemd `--user`, Python 3 stdlib.
- The installer prints the matrix but does not enforce the host version; outreach installer/preflight performs the real runtime checks.

### Install

Prerequisites: Linux with systemd `--user`, Python 3 (stdlib only), running `codync-host`, `~/.codync/token`, and `~/.codync/codync.db`.

```bash
git clone --recurse-submodules https://github.com/x1han/codync-diy.git
cd codync-diy
bash install-codync-diy.sh
```

For Antigravity CLI, the pinned outreach installer registers `codync_outreach` in `~/.gemini/config/mcp_config.json` and installs its skill/rules and delivery timer. For Claude Code, `install-codync-diy.sh` updates `~/.claude.json` for every explicit `--claude-project DIR` plus existing `$CODYNC_HOME/bots/*/workspace` directories (never `$HOME` itself). It preserves unrelated config, backs up existing files to `~/.claude.json.bak.<UTC timestamp>`, and writes atomically.

Options: `--allow-downgrade`, `--claude-project DIR` (repeatable), `--skip-outreach` (isolated testing of the packaging/registration layer), `--help`.

Verify after install:

```bash
python3 ~/.local/bin/codync-outreach-mcp.py --preflight
```

Tests:

```bash
python3 -m unittest discover -s tests -v
```
