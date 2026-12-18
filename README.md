# codync-diy

[中文](#中文) · [English](#english)

Codync DIY 单仓库（monorepo）：把 outreach MCP 传输扩展与 agent-blackboard 协作协议放在同一个自包含仓库中，统一安装、兼容矩阵与验证。无 submodule，不依赖独立组件仓库。

Codync DIY self-contained monorepo: bundles the outreach MCP transport extension and the agent-blackboard collaboration protocol with one installer, compatibility matrix, and test/CI layer. No submodules or separate component repositories are required.

> **非官方项目 / Unofficial project**: 与 Codync / leepokai 没有关联，也未获其背书或支持。本仓库不包含任何密钥、token 或内部信息。

---

## 中文

### 仓库布局

| 路径 | 组件 | 版本 | 层 | 状态 |
|---|---|---|---|---|
| `extensions/01-outreach` | outreach — external MCP transport bridge | 1.0.0 | L4/L5 传输 | 已冻结 |
| `extensions/02-blackboard` | agent-blackboard — 黑板状态机与确定性门禁 | 0.1.0 | L7 协作协议 | 活跃开发 |
| `ops/register-claude-mcp.py` | Claude Code `~/.claude.json` 注册助手 | — | 包装层 | — |
| `install-codync-diy.sh` | 统一安装入口 | — | 包装层 | — |

- `extensions/01-outreach` 是完整组件目录：代码、模板、安装器、测试、变异测试与说明（[README](extensions/01-outreach/README.md) / [USAGE](extensions/01-outreach/USAGE.md)）；由原 `codync-outreach` 独立仓库折叠而来，版本 1.0.0。
- `extensions/02-blackboard` 是 Python 库/协议组件（[README](extensions/02-blackboard/README.md)），不提供 MCP server，安装脚本不写入其宿主配置；其测试与基准在组件目录内运行。
- 机器可读元数据见 `registry.json`（内置组件注册表）；兼容矩阵见 `compatibility.json`；未来组件登记在 `registry.json` 的 `future_modules`。
- 历史 5.0.0 时代脚本副本（`codync/scripts`、`s2a-deploy/scripts`）仅为只读参考，不从这里运行或部署。

### 兼容矩阵

见 `compatibility.json`（安装脚本打印摘要，但不强制检查宿主版本；实际运行时检查由 outreach 安装器和 preflight 完成）：

| codync-host | 状态 | 验证日期 | 说明 |
|---|---|---|---|
| 2.64.3 | tested | 2026-12-18 | Linux + systemd --user；隔离测试群 live acceptance；Claude Code 后端在 codync-diy 之前需手动注册 MCP |

- 支持运行时：`Linux + systemd --user, Python 3 stdlib`。
- Antigravity CLI 后端：默认运行 outreach 安装器，自动把 `codync_outreach` 写入 `~/.gemini/config/mcp_config.json`，并安装最小 transport skill/rules 与 `codync-outreach-deliver.timer`。
- Claude Code 后端：`install-codync-diy.sh` 调用 `ops/register-claude-mcp.py`，为每个显式 `--claude-project DIR` 以及已存在的 `$CODYNC_HOME/bots/*/workspace` 在 `~/.claude.json` 中写入 `codync_outreach` stdio MCP 条目；不会自动注册 `$HOME`。

### 安装

前置：Linux + systemd `--user`，Python 3（仅标准库），`codync-host` 正在运行，存在 `~/.codync/token` 与 `~/.codync/codync.db`。

```bash
git clone https://github.com/x1han/codync-diy.git
cd codync-diy
bash install-codync-diy.sh
```

安装脚本行为：

1. 校验仓库根目录与 `extensions/01-outreach/ops/install-codync-outreach-mcp.sh` 存在；若 checkout 缺少该扩展，脚本提示重新 clone 或执行 `git checkout -- extensions/01-outreach`。
2. 从 `compatibility.json` 打印兼容矩阵摘要（含组件 `version` / `path`，不强制校验 `codync-host` 版本）。
3. 默认运行 `bash extensions/01-outreach/ops/install-codync-outreach-mcp.sh`：
   - Antigravity CLI：自动注册 `codync_outreach` 到 `~/.gemini/config/mcp_config.json`，并安装最小 transport skill/rules 与 `codync-outreach-deliver.timer`。
4. 调用 `ops/register-claude-mcp.py`，在 `~/.claude.json` 中为显式 `--claude-project DIR` 和自动发现的 `$CODYNC_HOME/bots/*/workspace` 注册 Claude Code MCP 条目。
5. 打印摘要并退出；若没有任何 Claude Code 项目目录，打印 warning 并退出 0。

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
bash -n install-codync-diy.sh \
  extensions/01-outreach/ops/install-codync-outreach-mcp.sh \
  extensions/01-outreach/tests/test-installer-migration.sh
python3 -m unittest discover -s tests -v
python3 -m unittest discover -s extensions/02-blackboard/tests -v
python3 extensions/02-blackboard/tests/mutation-blackboard.py
python3 extensions/01-outreach/tests/test-outreach.py \
  extensions/01-outreach/codync-outreach-mcp.py \
  extensions/01-outreach/codync-outreach-deliver.py
bash extensions/01-outreach/tests/test-installer-migration.sh
```

测试全部使用临时 `HOME` 与临时 `CODYNC_HOME`，不会触碰真实 `~/.claude.json` 或 systemd。CI 在 Ubuntu + Python 3.12 上运行全仓 Python 编译、bash 语法检查、全仓 UTF-8 无 BOM / LF 扫描、全仓脱敏门禁、根目录测试、blackboard 单测与变异测试、outreach 单测/安装迁移测试与变异测试（不写死变异数量）。

### 安全与边界

- 本仓库及其脚本不包含、不读取、不打印任何 token、私钥或内部节点口令。
- `outreach` 是冻结的 L4/L5 传输组件；根目录包装层只负责统一安装、兼容矩阵和 Claude Code 注册，不修改其核心代码。
- 所有组件源码随本仓库分发，安装时不需要初始化或更新 submodule。

---

## English

### Layout

| Path | Component | Version | Layer | Status |
|---|---|---|---|---|
| `extensions/01-outreach` | outreach — external MCP transport bridge | 1.0.0 | L4/L5 transport | Frozen |
| `extensions/02-blackboard` | agent-blackboard — blackboard state machine and deterministic gates | 0.1.0 | L7 collaboration protocol | Active |
| `ops/register-claude-mcp.py` | Claude Code `~/.claude.json` registration helper | — | Packaging | — |
| `install-codync-diy.sh` | Unified installer entry point | — | Packaging | — |

- `extensions/01-outreach` is the complete outreach component (code, templates, installer, tests, mutation harness, docs: [README](extensions/01-outreach/README.md), [USAGE](extensions/01-outreach/USAGE.md)); folded in from the former `codync-outreach` standalone repo at version 1.0.0.
- `extensions/02-blackboard` is the Python library/protocol component ([README](extensions/02-blackboard/README.md)); it provides no MCP server and the installer does not write host configuration for it.
- Machine-readable metadata lives in `registry.json`; the compatibility matrix lives in `compatibility.json`; planned components are listed under `future_modules` in `registry.json`.
- Historical 5.0.0-era script copies under `codync/scripts` and `s2a-deploy/scripts` are read-only snapshots and must not be run, edited, or deployed from.

### Compatibility

`compatibility.json` records the tested host matrix and bundled component requirements:

- `codync-host` 2.64.3: tested 2026-12-18 (Linux + systemd `--user`; live acceptance in an isolated test group; Claude Code backend bots needed manual MCP registration before codync-diy).
- Supported runtime: Linux + systemd `--user`, Python 3 stdlib.
- The installer prints the matrix but does not enforce the host version; the outreach installer/preflight performs the real runtime checks.
- Antigravity CLI backend: the default outreach installer registers `codync_outreach` in `~/.gemini/config/mcp_config.json` and installs its skill/rules and delivery timer. Claude Code backend: `install-codync-diy.sh` registers `codync_outreach` in `~/.claude.json` for every explicit `--claude-project DIR` plus existing `$CODYNC_HOME/bots/*/workspace` directories (never `$HOME` itself); it preserves unrelated config, backs up existing files to `~/.claude.json.bak.<UTC timestamp>`, and writes atomically.

### Install

Prerequisites: Linux with systemd `--user`, Python 3 (stdlib only), running `codync-host`, `~/.codync/token`, and `~/.codync/codync.db`.

```bash
git clone https://github.com/x1han/codync-diy.git
cd codync-diy
bash install-codync-diy.sh
```

The installer verifies the repo root and the bundled outreach installer, prints the compatibility summary, delegates to `bash extensions/01-outreach/ops/install-codync-outreach-mcp.sh` (forwarding `--allow-downgrade` when requested), and registers Claude Code projects via `ops/register-claude-mcp.py`. If the outreach extension is missing from the checkout, it fails with re-clone / `git checkout -- extensions/01-outreach` guidance.

Options: `--allow-downgrade`, `--claude-project DIR` (repeatable), `--skip-outreach` (isolated testing of the packaging/registration layer), `--help`.

Environment: `PYTHON` (default `python3`), `CODYNC_HOME` (default `$HOME/.codync`), `CODYNC_PORT` (default `19222`).

Verify after install:

```bash
python3 ~/.local/bin/codync-outreach-mcp.py --preflight
```

### Testing

```bash
bash -n install-codync-diy.sh \
  extensions/01-outreach/ops/install-codync-outreach-mcp.sh \
  extensions/01-outreach/tests/test-installer-migration.sh
python3 -m unittest discover -s tests -v
python3 -m unittest discover -s extensions/02-blackboard/tests -v
python3 extensions/02-blackboard/tests/mutation-blackboard.py
python3 extensions/01-outreach/tests/test-outreach.py \
  extensions/01-outreach/codync-outreach-mcp.py \
  extensions/01-outreach/codync-outreach-deliver.py
bash extensions/01-outreach/tests/test-installer-migration.sh
```

CI runs on Ubuntu + Python 3.12: full-tree Python compilation, bash syntax checks, UTF-8 no-BOM/LF scan, sanitization gate, root tests, blackboard unit tests and mutation harness, and outreach unit tests, installer migration test, and mutation harness. Mutation jobs do not hardcode expected mutant counts.

### Security and boundaries

- No tokens, private keys, or internal node credentials are included, read, or printed by this repository.
- `outreach` is a frozen L4/L5 transport component; the root packaging layer only orchestrates installation, compatibility reporting, and Claude Code registration.
- All component source is vendored in this repository; installation does not require initializing or updating any submodule.
