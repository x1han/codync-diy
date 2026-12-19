# codync-diy

## 项目简介

codync-diy 是 Codync 的外部增强扩展集合，所有能力都运行在宿主之外，不修改 codync-host 宿主源码。本项目为社区维护的非官方项目，与 Codync 无隶属关系。

## 内置扩展一览

| 扩展 | 版本 | 解决什么 | 何时使用 |
|---|---|---|---|
| [`outreach`](extensions/outreach/README.md) | 1.0.0 | 跨 bot 通信：工作单投递与结果回传、群聊触发、群安全护栏 | bot 需要在私聊或群聊之间传递工作并回收结果时 |
| [`blackboard`](extensions/blackboard/README.md) | 0.2.0 | 基于共享黑板的开发协作状态机：确定性门禁与独立复验；新增只读团队绑定加载器 | 中大型、高可靠要求的开发任务需要可验证交付流程时 |
| [`bpc.manage`](extensions/bpc.manage/README.md) | 0.2.0 | 常驻指令与规则编译器：配置/清单校验、确定性编译、`on_demand` 只读安装、漂移检查、`updateBot` 下发与 `rollback` | 需要按统一配置生成、校验并发布/回滚 bot 常驻指令时 |

仓库根入口 `codync-diy`（`ops/codync-diy.py` + 可执行包装）为 L2/L4/L7 的薄集成层：只消费同一份 `team_profile.json`，提供 `sync` 与 `check` 两个子命令，不跨扩展执行 Python import。

## 分层关系

`outreach` 位于 L4/L5 传输层，`blackboard` 位于 L7 协作执行层，`bpc.manage` 位于 L2 指令编译层；三者解耦，可独立使用，也可组合使用。根入口 `codync-diy` 通过子进程调用各扩展脚本，消费 `team_profile.json` 做统一投影与联检。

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

### 根入口 `codync-diy sync` / `codync-diy check`

根仓库自带可执行 `codync-diy`（在仓库根目录直接运行 `./codync-diy`；也可软链到 PATH，例如 `ln -s "$PWD/codync-diy" ~/.local/bin/codync-diy`，包装脚本按真实路径定位 `ops/codync-diy.py`）。它只依赖 Python 3.12 标准库，通过子进程调用 `extensions/bpc.manage/scripts/bpc_manage.py` 与 `extensions/outreach/codync-outreach-mcp.py`，不 import 任何扩展模块。

默认配置布局：

```
$CODYNC_HOME/
  diy/
    team_profile.json          # 共享组织配置（可由 --profile 覆盖）
    manifests/*.json           # 每个 bot 的 bpc.manage manifest（可由 --manifests-dir 覆盖）
    projections.json           # sync 记录的投影 hash 状态（0600）
  outreach/group_policy.json   # outreach 策略投影（保留既有非托管字段/groups）
  blackboard/team_bindings.json # blackboard 只读团队绑定投影
  bots/<bot-id>/workspace/bpc.manage/on_demand/*.md  # 默认 bot 只读 on_demand 安装路径
```

```bash
# 预演：校验 team_profile、编译/预演 on_demand 安装、展示三端投影计划，不写文件
./codync-diy sync --dry-run

# 实际同步：校验 → 驱动 bpc.manage 安装只读 on_demand 文档 → 投影 outreach/group_policy.json
# 与 blackboard/team_bindings.json → 写入 diy/projections.json
./codync-diy sync --codync-home "$CODYNC_HOME"

# 可选：同时通过宿主公开 updateBot API 应用编译后的常驻指令
./codync-diy sync --apply --codync-home "$CODYNC_HOME"

# 联检：outreach --preflight + bpc.manage validate/check-live + 三方投影 hash 一致性
./codync-diy check --codync-home "$CODYNC_HOME"
./codync-diy --version
./codync-diy --help
```

- `sync` 细节：
  - 先调用 `bpc.manage validate-profile` 校验 `team_profile.json`，再对每个 manifest 调用 `install-on-demand`；非 `--dry-run` 时继续调用 `validate` 校验已安装 `on_demand` 目标并记录 `compiled_sha256`。指定 `--apply` 时再调用 `apply`（仅经宿主 `POST /api/updateBot`）。
  - `on_demand` 安装根优先用 manifest 的 `on_demand_install_root`；否则只读读取 `$CODYNC_HOME/codync.db` 中匹配 `deploy.target` 的 bot `config.cwd`，再回退 `$CODYNC_HOME/bots/<bot-id>/workspace`（仅含 `on_demand` 的清单在 DB 缺失/不可读或目标不可解析时返回 exit 2；不含 `on_demand` 的清单不因 DB 问题失败）。安装目标为 `<install-root>/bpc.manage/on_demand/<id>.md`（只读 `0444`）。
  - `outreach/group_policy.json` 只改写由 `team_profile.outreach` 管理的字段（默认托管 `briefing_mode=dri`、`allow_cross_group_reach=false`、`brief_quota_without_boss=3`、`strict_workorder=false`，可在 `team_profile.outreach` 中覆盖，另支持 `chief` 与三类模板字段）；保留既有 `version`、`groups`、自定义 `defaults` 与其他顶层字段。旧文件存在且内容将变化时先写 `group_policy.json.bak.<UTC时间戳>` 备份，并在状态中记录旧/新文件 hash。
  - `blackboard/team_bindings.json`（Schema `codync-diy/blackboard-bindings/v1`）由成员 `governance_role` 与 `capabilities` 生成：`admin`/`lead` → `coordinator`，`worker:*` → `developer`，`lens:*` → `verifier` 与 `lenses` 列表。旧形状 `team_profile` 的 `workers` 条目未声明 `capabilities` 时默认注入 `worker:code`（→ `developer`），`lenses` 条目默认注入 `lens:verdict_only`（→ `verifier`），旧 `admin`/`lead` 保留为 `coordinator`；`members` 条目不自动注入能力标签。`blackboard` 通过只读加载器 `extensions/blackboard/core/team_bindings.py` 消费；文件不存在返回 `None`，损坏抛 `TeamBindingsError`。
  - `--codync-home` 解析后若位于公开仓库目录树内，`sync` 拒绝写入（exit 2）。
  - `$CODYNC_HOME/diy/projections.json` 记录 `profile_sha256`、outreach 托管字段 hash 与文件 hash（含备份/前值 hash）、blackboard 文件 hash、每个 manifest 的 manifest/compiled hash。
- `check` 细节：串联 outreach `--preflight`、每个 manifest 的 `bpc.manage validate`/`check-live`、`validate-profile`，并校验 `team_profile.json` 与三端投影（group_policy、team_bindings、bpc 编译/安装）的 hash/托管字段一致性。输出可读步骤摘要；退出码 `0` 全部通过，`1` 漂移/确定性校验失败（含缺 profile、`diy/projections.json` JSON 损坏、投影/manifest/compiled/check-live 漂移、state 缺少 manifest 记录、preflight 失败），`2` 不可判定（含缺投影状态或 state schema 不符、缺 manifests 目录、缺 token、缺宿主数据库或含 `on_demand` 清单无法解析安装根）；缺 profile 按 `validate-profile` 的确定性错误归 `1`，投影状态 JSON 损坏归 `1`。输出中的 token 与 `$CODYNC_HOME`/公开仓根路径会替换为 `[REDACTED]` / `$CODYNC_HOME` / `$REPO`；调用方通过 `--profile`/`--manifests-dir`/`--local-root`/`--builtin-root` 传入的其他绝对路径可能在错误信息中原样显示。
- `--profile`、`--manifests-dir`、`--local-root`、`--builtin-root`、`--codync-home` 可用于 `sync` 与 `check`。

## 旧接口兼容性

- `outreach` 5 个核心模块（`codync-outreach-mcp.py`、`codync-outreach-deliver.py`、`codync-outreach-room.py`、`codync-outreach-state.py`、`codync-outreach-workorder.py`）保持零改动；`group_policy.json` 原有字段、默认值与分层优先级不变，根入口只更新托管字段并保留其余内容。
- `blackboard` 既有状态机、适配器与库接口不变；仅新增可选只读模块 `core/team_bindings.py` 及测试。
- `bpc.manage` 保持 `bpc.manage/v1` Schema 标识与既有命令语义；新增 `validate-profile`、`install-on-demand`、`rollback` 与编译选项 `--install-root`；`--codync-home` 从既有 `diff`/`check-live`/`apply` 推广到 `validate`/`build`/`install-on-demand`/`rollback`（`validate-profile` 仅接受 `--profile`，不支持 `--codync-home`）。旧 `admin`/`workers`/`lenses` 形状的 `team_profile.json` 继续通过校验与编译（见 `examples/team_profile.legacy.example.json`）；旧清单省略 `budget` 时默认值改为 `warn_chars=2600`、`max_chars=3800`。带 `on_demand` 的清单现在需先运行 `install-on-demand`，且编译类命令会校验已安装只读目标；编译产物中的 `on_demand` 指针输出真实可读路径，不再输出 `local:`/`builtin:` 符号引用。`apply` 现有调用与快照格式保持兼容，`rollback` 消费同一 `bpc.manage/rollback/v1` 快照。

## 环境与兼容

- 运行时：Linux + systemd `--user`，Python 3.12（仅标准库），已测试 `codync-host 2.64.3`；详见 `compatibility.json`。
- `outreach` 只读访问本地 SQLite，并调用 `127.0.0.1:19222` 本地 API。
- `blackboard` 不依赖宿主运行时，需要 Python 标准库与 Git；新增团队绑定加载器只读消费 `$CODYNC_HOME/blackboard/team_bindings.json`。
- `bpc.manage` 只依赖 Python 3.12 标准库：`validate-profile` 与文件对比 `diff --left/--right` 无条件不依赖 codync-host 运行时；`validate`/`build`/`install-on-demand`/`diff --against` 仅在清单不含 `on_demand` 或显式提供 `--install-root` / `manifest.on_demand_install_root` 时不依赖宿主。含 `on_demand` 且走回落解析时，上述命令会读取 `$CODYNC_HOME/codync.db`（缺失/不可读即 exit 2）或回落到 `$CODYNC_HOME/bots/<bot-id>/workspace`。`check-live`/`diff --live`/`apply`/`rollback` 始终依赖宿主运行时：只读访问 `$CODYNC_HOME/codync.db` 与 `$CODYNC_HOME/token`；`apply`/`rollback` 仅通过宿主本地 `updateBot` API 下发，编译产物硬上限 3800 字符。
- 根入口 `codync-diy` 只依赖 Python 3.12 标准库；`sync`/`check` 的离线测试使用临时 `CODYNC_HOME`、临时 SQLite、模拟 HTTP 宿主，不触碰真实 Bot 配置、真实 `group_policy` 或凭据。

## 目录导航

- `extensions/outreach/` — outreach 扩展（[README](extensions/outreach/README.md) / [USAGE](extensions/outreach/USAGE.md)）
- `extensions/blackboard/` — blackboard 扩展（[README](extensions/blackboard/README.md)）
- `extensions/bpc.manage/` — bpc.manage 扩展（[README](extensions/bpc.manage/README.md) / [SPEC](extensions/bpc.manage/SPEC.md)）
- `codync-diy`、`ops/codync-diy.py` — 根入口 `sync`/`check` 薄集成
- `install-codync-diy.sh`、`ops/register-claude-mcp.py` — 统一安装与 Claude Code 注册
- `registry.json`、`compatibility.json` — 组件注册表与兼容矩阵
- `CHANGELOG.md`、`HISTORY.md` — 版本与历史记录

MIT License
