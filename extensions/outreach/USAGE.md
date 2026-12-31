# codync-outreach

> **已退役/归档（RETIRED 2026-12-30）**：本扩展不再安装、不再默认启用，也不得修补后重装回生产；请使用 Codync 2.66.1 原生 `send_message` + `rounds` + `publish_artifact`。以下内容仅作历史归档参考；仅显式 `--enable-retired-outreach` 才会恢复旧的安装路径；直接执行归档 installer 还需显式 `CODYNC_ENABLE_RETIRED_OUTREACH=1`。详见 [README](README.md)。

> **Component guide**: this is the component guide for the `extensions/outreach` outreach extension inside the [x1han/codync-diy](https://github.com/x1han/codync-diy) monorepo (folded in from the former standalone `codync-outreach` repo). Paths written as `extensions/outreach/...` are relative to the `codync-diy` repo root; inside this component directory, use the same paths without that prefix (for example `CODYNC_ENABLE_RETIRED_OUTREACH=1 bash ops/install-codync-outreach-mcp.sh`). Whole-stack installation and the compatibility matrix live at the `codync-diy` repo root.

[English TL;DR](#english-tldr--quick-start) · [安装](#安装) · [预检](#预检-preflight) · [工具](#工具一览) · [权限与信任模型](#权限与信任模型) · [Live acceptance](#live-acceptance-codync-host-2643)

> **非官方项目**：本项目与 Codync / leepokai 没有关联，也未获其背书或支持。
> 这是一个社区维护的扩展，依赖 Codync 宿主当前对外暴露的本地 API 与 SQLite 结构，升级宿主后可能需要调整。

**Tested against: codync-host 2.64.3**（live acceptance 已于 2026-12-18 通过，见下）

| 组件 | 版本 / 环境 | 状态 |
|---|---|---|
| codync-host | 2.64.3 | 已验证（Linux + systemd --user，Python 3 标准库；2026-12-18 live acceptance 通过，见下） |
| codync-host | 其他版本 | 未验证；数据库列或本地 API 变更可能导致不可用 |
| 运行环境 | Linux + systemd --user、Python 3（仅标准库） | 支持 |
| 支持的 MCP 客户端 | Antigravity CLI（默认配置路径） | 已内置安装流程 |
| Claude Code 后端（`backend=claude`） | 手动注册（见下方） | 2026-12-18 live acceptance 使用 |
| 其他 MCP 客户端 | 任何支持 stdio MCP 的客户端 | 需按下方 JSON 手动注册 |

---

## English TL;DR / Quick Start

Unofficial, external MCP transport bridge for Codync bots. It does **not** patch the host binary. It runs as your user, reads the host's SQLite database read-only, and calls the host's local API at `127.0.0.1:19222`.

Two lanes:

- **Lane A — reach a bot**: post a work order (`body` by default; legacy/strict three-part fields optional) into another bot's own chat and let its turn start a background thread; the delivery timer brings the result back to the caller's chat and wakes it.
- **Lane B — reach a room**: post a trigger line into a group and wake one member; that member answers in the room in its own voice.

The transport layer does **not** install or require team roles, reporting hierarchy, or a writing style. `strict_workorder` defaults to `false`; wording templates are neutral and configurable in `group_policy.json`. An optional sanitized team/writing template is provided at `extensions/outreach/examples/team-rules-template.md` for reference only and is not installed by default.

Quick start on Linux (systemd --user, Python 3):

```bash
git clone https://github.com/x1han/codync-diy.git
cd codync-diy
CODYNC_ENABLE_RETIRED_OUTREACH=1 bash extensions/outreach/ops/install-codync-outreach-mcp.sh
# 或在 extensions/outreach 目录内：CODYNC_ENABLE_RETIRED_OUTREACH=1 bash ops/install-codync-outreach-mcp.sh
python3 ~/.local/bin/codync-outreach-mcp.py --preflight
```

The installer copies the server and modules into `~/.local/bin`, registers `codync_outreach` in the Antigravity CLI config `~/.gemini/config/mcp_config.json`, installs the minimal transport skill and transport rules, creates a user systemd timer (one pass every 20s), runs the test suite and a stdio smoke check, and finishes with a **non-fatal** preflight. Preflight exits `0` when the token, database, usable bot, and host API all answer; otherwise it prints `[FAIL]` lines and exits non-zero without tracebacks. If a bot runs the Claude Code backend (`backend=claude`), register the same server manually in Claude Code (see 环境要求).

Verify locally:

```bash
python3 extensions/outreach/tests/test-outreach.py \
  extensions/outreach/codync-outreach-mcp.py \
  extensions/outreach/codync-outreach-deliver.py
python3 extensions/outreach/mutation-outreach.py
```

Requires a running Codync host with `~/.codync/token` and `~/.codync/codync.db`. Tested against `codync-host 2.64.3` — live acceptance passed on 2026-12-18 (see Live acceptance). Not affiliated with Codync / leepokai. MIT licensed.

---

## 这是什么

`outreach` 是一个**运行在宿主之外**的 MCP stdio 服务器，加一个 systemd --user 定时器，只负责传输层的两半：

1. **路一 · 找人干活**：把工作单投进目标 bot 自己的私聊，让目标在自己的回合里起后台 thread（例如 Claude Code）。工作完成后，由回传定时器把结果投回派活者的私聊，并唤醒派活者。全程不需要轮询。默认工作单只要求一个非空的通用 `body`；**可选**开启严格三段校验（`goal` / `context` / `acceptance`）。
2. **路二 · 进群说话**：在私聊里的 bot 通过 `speak_in_group` 往群里投一行触发语并点名一个成员，被点名的成员在群里用自己的话回答。

它不规定团队角色、汇报关系或写作口径；这些属于使用方自己的配置，默认安装不会写入任何团队规则或写作规则。

**它从不修改宿主二进制**，也不是 Codync 插件。它只做两件事：

- 以只读方式打开 `~/.codync/codync.db`（`sqlite3` URI `mode=ro`）；
- 携带 `~/.codync/token`，调用 `http://127.0.0.1:19222/api/<method>` 的本地 API。

工具以 bot 的**工作目录**识别调用者身份（`from` 参数只是抬头，不作数）。没有工作目录匹配时，写操作会被拒绝。

### 传输层解耦

- **工作单**：保留 `codync-outreach-workorder.py`。默认（`strict_workorder: false`）接受任意非空 `body`，也兼容旧调用方的 `goal` / `context` / `acceptance`（原样接受，不做长度/结构门槛）。开启 `strict_workorder: true` 后，原来的三段严格校验（最小长度、占位词、重复文本等）完全按旧规则执行。
- **模板**：`templates/codync-outreach-skill.md` 只描述工具、完成标记和传输护栏；`templates/codync-outreach-rules.md` 只保留最小通用传输规则。团队角色/协作/写作风格示例移到 `examples/team-rules-template.md`（仅参考，安装脚本**不安装**）。
- **回群文案**：所有系统群触发消息使用 `[outreach]` 前缀；`speak_in_group` 转发的群消息使用 `[outreach · <name>]`（无来源时 `[outreach]`）。回群简报、回群提示与关闭提醒的位置保持原机制，但默认文案改成中性传输措辞，并可通过策略文件覆盖。
- **不改机制**：完成标记协议、单活锁、自派护栏、回传定时器、群预算、跨群边界、preflight 全部保留。

---

## 目录结构

```text
extensions/outreach/
├── README.md
├── USAGE.md                            # 本完整说明（原独立仓库 README）
├── HISTORY.md
├── CHANGELOG.md
├── LICENSE
├── codync-outreach-mcp.py          # MCP stdio 服务器 + 6 个工具 + preflight
├── codync-outreach-deliver.py      # 回传定时器（每次运行一遍）
├── codync-outreach-workorder.py    # 工单合成/校验、完成标记、简报行、中性默认模板
├── codync-outreach-state.py        # 工单文件、锁、清理、状态目录
├── codync-outreach-room.py         # 群预算/成环/刷屏/简报配额
├── mutation-outreach.py            # 变异测试（验证测试能抓住旧行为）
├── templates/
│   ├── codync-outreach-skill.md    # 最小传输用法 skill
│   └── codync-outreach-rules.md    # 最小通用传输规则
├── examples/
│   └── team-rules-template.md      # 可选团队/写作规则参考（默认不安装）
├── tools/
│   └── codync-set-instructions.py  # 通过宿主内部 updateBot API 写入常驻指令
├── ops/
│   └── install-codync-outreach-mcp.sh
└── tests/
    ├── test-outreach.py
    └── test-installer-migration.sh
```

仓库根的 `.github/workflows/ci.yml` 统一运行本扩展的编译、语法检查、迁移测试、单元测试、变异测试与脱敏门禁。

---

## 环境要求

- **Linux**，使用 `systemd --user` 运行回传定时器。
- **Python 3**（只用标准库，无需 pip 依赖）。
- **Codync 宿主正在运行**，并且存在：
  - `~/.codync/token`（本地 API bearer token，可读、非空）；
  - `~/.codync/codync.db`（至少包含 `bots`、`entries`、`kv` 表及所需列）。
- **Antigravity CLI** 默认从 `~/.gemini/config/mcp_config.json` 读取 MCP 服务器配置；共享 skill 默认安装到 `~/.gemini/config/skills/codync-outreach/SKILL.md`。
- **Claude Code 后端（`backend=claude`）**：不会读取 Antigravity 的 `~/.gemini/config/mcp_config.json`，需要手动把同一个 stdio 服务器注册到 Claude Code，例如在该 bot 的工作目录执行：

  ```bash
  claude mcp add -s local codync_outreach /usr/bin/python3 "$HOME/.local/bin/codync-outreach-mcp.py"
  ```

  或在客户端配置中加入下方同样的 `mcpServers` 条目。注册后让 bot 开一个新会话。安装脚本仍只自动写 Antigravity 的 `mcp_config.json`，不会修改 Claude Code 配置。
- **其他 MCP 客户端**：手动在客户端配置中注册一个 stdio 服务器即可，例如：

```json
{
  "mcpServers": {
    "codync_outreach": {
      "command": "/usr/bin/python3",
      "args": ["/home/<your-user>/.local/bin/codync-outreach-mcp.py"]
    }
  }
}
```

如果宿主目录或端口不是默认值，在注册项里加 `env`：

```json
{
  "mcpServers": {
    "codync_outreach": {
      "command": "/usr/bin/python3",
      "args": ["/home/<your-user>/.local/bin/codync-outreach-mcp.py"],
      "env": {
        "CODYNC_HOME": "/srv/codync-home",
        "CODYNC_PORT": "19222"
      }
    }
  }
}
```

---

## 安装

```bash
git clone https://github.com/x1han/codync-diy.git
cd codync-diy
CODYNC_ENABLE_RETIRED_OUTREACH=1 bash extensions/outreach/ops/install-codync-outreach-mcp.sh
```

安装脚本会做这些事：

1. 检查所需源码、模板、测试存在，并检测 Python 3（可用 `PYTHON=/path/to/python3` 或 PATH 中的命令名如 `PYTHON=python3.12` 覆盖）。
2. 读取服务器内 `SERVER_VERSION`，拒绝用更旧的暂存版本覆盖已安装版本；旧版迁移可显式加 `--allow-downgrade`（见下），`--help` 查看命令行选项。
3. 把 5 个 Python 模块（MCP 服务器、回传定时器、workorder/state/room 模块）和 `tools/codync-set-instructions.py` 装到 `~/.local/bin`。
4. 安装最小传输规则到 `~/.local/share/codync-outreach/outreach-rules.md`，安装最小传输 skill 到 `~/.gemini/config/skills/codync-outreach/SKILL.md`。**不安装**写作规则、`examples/team-rules-template.md` 或任何团队规则（旧写作模板已脱敏并入可选的示例模板）。
5. 创建 `$CODYNC_HOME/outreach/group_policy.json`（若不存在；**从不覆盖**已有文件），初始内容包含 `"defaults": {"strict_workorder": false}` 与空的 `"groups"`。
6. 备份并更新 `~/.gemini/config/mcp_config.json`，写入 `codync_outreach` 条目（使用检测到的 Python 路径；非默认 home/port 时自动写入 `env`）。
7. 写入并启用 systemd --user 定时器 `codync-outreach-deliver.timer`（每 20 秒运行一次 `codync-outreach-deliver.py`，oneshot）。
8. 运行语法/编码检查（UTF-8 无 BOM、LF）、单元测试、stdio 冒烟调用（列出并调用 6 个工具）、假目标的回传验证，以及真实执行一次定时器。
9. 最后运行 `--preflight`；即使 preflight 失败，安装仍算完成并返回 0，只打印非致命警告，提示宿主就绪后重跑 preflight。

> **定时器持久化**：`systemctl --user enable --now` 只对当前用户会话生效。无图形登录/希望注销后继续跑时，按需执行 `loginctl enable-linger "$USER"`。可用 `systemctl --user status codync-outreach-deliver.timer` 与 `systemctl --user list-timers` 检查。

### 升级、旧版迁移与回滚

- **正常升级**：重新运行 `CODYNC_ENABLE_RETIRED_OUTREACH=1 bash extensions/outreach/ops/install-codync-outreach-mcp.sh`。安装脚本比较暂存 `SERVER_VERSION` 与已安装 `SERVER_VERSION`；新版本或相同版本允许继续，暂存版本更旧时默认拒绝，避免陈旧目录覆盖已安装版本。
- **旧版迁移**：若已安装的是旧部署且 `SERVER_VERSION` 更老（例如旧版记录为 `5.0.0`，公开版本为 `1.0.0`），确认这是从旧部署迁移到本组件后，显式运行：

  ```bash
  CODYNC_ENABLE_RETIRED_OUTREACH=1 bash extensions/outreach/ops/install-codync-outreach-mcp.sh --allow-downgrade
  ```

  脚本会打印 warning 并继续安装 `1.0.0`；不带该参数时仍会拒绝并提示使用 `--allow-downgrade`。`CODYNC_ENABLE_RETIRED_OUTREACH=1 bash extensions/outreach/ops/install-codync-outreach-mcp.sh --help` 查看用法。迁移不会删除旧状态目录；`group_policy.json` 若已存在则不会被覆盖。
- **回滚**：本扩展不修改宿主二进制。回滚到旧部署时，重新部署旧版本文件并运行旧版安装流程，或按下方“卸载与回滚”移除本扩展安装物；MCP 配置备份位于 `~/.gemini/config/mcp_config.json.bak.*`。不要用 `--allow-downgrade` 把陈旧暂存目录当作正常升级来绕过版本检查。

---

## 环境变量

| 变量 | 默认值 | 用途 |
|---|---|---|
| `CODYNC_HOME` | `~/.codync` | 宿主数据目录；读取 `token`、`codync.db`，写入 `outreach/` 状态与指令备份 |
| `CODYNC_PORT` | `19222` | 宿主本地 API 端口（需为 `1..65535` 的整数） |
| `CODYNC_MCP_CONFIG` | `~/.gemini/config/mcp_config.json` | 安装脚本写入的 MCP 配置路径 |
| `CODYNC_SKILL_DIR` | `~/.gemini/config/skills/codync-outreach` | 安装脚本写入共享 skill 的目录 |

另有 `PYTHON`（仅安装脚本使用）可指定 Python 3 可执行文件路径，或 PATH 中的命令名（通过 `command -v "$PYTHON"` 解析）。安装脚本会把生效的 `CODYNC_HOME` / `CODYNC_PORT` 导出给子进程，并写进 systemd service 的 `Environment=`，以及非默认时的 MCP 注册 `env`。

---

## 预检 (preflight)

```bash
python3 ~/.local/bin/codync-outreach-mcp.py --preflight
```

预检只读、不打印 token 内容、每个检查单独捕获异常、不输出 traceback。检查项：

```text
[ok] token: readable and non-empty
[ok] db: <path> has the required tables and columns
[ok] bot: <id> (first usable bot of N)
[ok] api: history answered for <id>
[ok] work_status: chatCall work_status answered for <id>
```

任何一项失败会输出 `[FAIL] ...`，整体退出码为 `1`；全部通过退出码为 `0`。没有 token 或没有可用 bot 时，会输出 `[FAIL] api/work_status: not checked (...)`。

**排障提示**：

- `[FAIL] token`：确认宿主已运行、`$CODYNC_HOME/token` 存在且非空、权限可读。
- `[FAIL] db`：确认 `$CODYNC_HOME/codync.db` 存在；检查宿主版本（已验证 2.64.3）以及 `bots` / `entries` / `kv` 的列是否匹配；数据库可能被锁或路径不对。
- `[FAIL] bot`：数据库里只有 `thread-*`、已删除、`kind == "group"` 或 `hidden` 的 bot；至少保留一个可用的普通 bot。
- `[FAIL] api` / `[FAIL] work_status`：确认宿主监听 `127.0.0.1:$CODYNC_PORT`，token 有效，宿主版本兼容。注意 `history` 或 `chatCall` 的本地 API 形状变更会导致失败。

---

## Live acceptance (codync-host 2.64.3)

**状态：PASSED — 2026-12-18 已在 `codync-host 2.64.3` 的隔离测试群完成端到端实测**（Linux + systemd --user，Python 3，测试 bot 为 Claude Code 后端并按上方方式手动注册 MCP；使用默认策略 `strict_workorder: false`）。实测结果：

1. **Preflight**：`python3 ~/.local/bin/codync-outreach-mcp.py --preflight` 输出 `token` / `db` / `bot` / `api` / `work_status` 五项 `[ok]`，退出码 0；空 `CODYNC_HOME` 环境输出逐项 `[FAIL]`、退出码 1、无 traceback。
2. **Generic reach + marker return**：调用方 bot 在私聊回合调用 `reach`，只传 `to` / `title` / `body`（未传 `goal`/`context`/`acceptance`）；工作单生成 8 位十六进制 `shortId`，目标私聊收到的是通用正文（无三段标题），目标回复末行带 `[OUTREACH_DONE:<shortId>]`；回传定时器把结果以 `【outreach 回流】` 投回调用方私聊，任务状态变为 `delivered`。
3. **reach_self group trigger**：群聊回合调用 `reach_self`（只传 `title` / `body`）；工作单带源群 origin 进入调用方私聊并排队，私聊回合回复标记后任务变为 `delivered`；系统回群简报以 `[outreach]` 前缀、`pasted` 用户条目发进源群并点名目标，目标随后被唤醒并在群里回应。
4. **speak_in_group**：私聊回合调用 `speak_in_group` 点名一个群成员；群里出现 `pasted` 的 `[outreach · <name>] @<member>` 触发语，被点名成员在群里用自己的话回答。`@all` / `@everyone` 与不点名调用由单元测试与安装脚本 stdio 冒烟覆盖拒绝路径。

本地验证同日完成：582 项单元测试全绿、53/53 变异捕获、`py_compile`、`bash -n` 与安装脚本旧版迁移测试通过。任何宿主版本变化后先重跑上述流程与本地测试。

---

## 常驻指令（standing instructions）

宿主把 bot 的 `description` 字段当作系统提示词。`extensions/outreach/tools/codync-set-instructions.py` 只替换其中一个 `## <section>` 段，其余内容保留。该脚本依赖宿主内部的 `updateBot` API（不是公开稳定契约，宿主升级后可能变化）。

```bash
# 先看会改什么，不写入
python3 extensions/outreach/tools/codync-set-instructions.py \
  --bot "<bot-name>" \
  --section "outreach transport" \
  --file extensions/outreach/templates/codync-outreach-rules.md \
  --dry-run

# 实际写入（会先备份）
python3 extensions/outreach/tools/codync-set-instructions.py \
  --bot "<bot-name>" \
  --section "outreach transport" \
  --file extensions/outreach/templates/codync-outreach-rules.md
```

注意：

- 写入前会把旧 `description` 备份到 `$CODYNC_HOME/instruction-backups/<bot-id-prefix>-<timestamp>.md`。
- 它调用宿主内部 `updateBot` API（不是公开稳定契约）；写入后会回读确认保存内容是否一致。
- bot 在**新会话**开始前会继续使用旧指令；需要新开会话/新回合才生效。
- 默认只建议写入最小通用传输规则 `templates/codync-outreach-rules.md`；`examples/team-rules-template.md` 仅作为可选的团队角色/写作风格参考，默认不安装、不写入。`templates/codync-outreach-skill.md` 作为共享 skill 安装到技能目录。

---

## 工具一览

6 个 MCP 工具（服务器名 `codync_outreach`）：5 个核心操作工具 + 1 个名录工具。

| 工具 | 作用 |
|---|---|
| `reach` | 路一：把工作单投进目标 bot 自己的私聊；默认接受非空 `body`，兼容旧 `goal` / `context` / `acceptance`，开启 `strict_workorder` 时按旧三段严格校验。结果由回传定时器送回。 |
| `reach_self` | 路一'：把工作单投进调用者自己的私聊，供群回合被交办的 bot 起自己的后台 thread。有 3 道护栏（同时只接一份、两次自派间隔 60 秒、【自派】回合内不能自派）。 |
| `reach_status` | 路一：读取目标的最新回复、后台任务状态、工单是否已回传；支持 `waitSeconds` 等待结果。 |
| `reach_close` | 路一：派活者显式关单（`state=aborted`），释放“一个目标一份活”的锁；记录保留。 |
| `speak_in_group` | 路二：往群聊投一行触发语并点名一个成员，让该成员在群里用自己的话回答。消息带 `[outreach · <name>]` 前缀（`raw` 可去掉）。 |
| `list_reach_targets` | 列出可派活的 bot 与可发言的群。 |

工具的工作目录身份校验、完成标记协议（末行 `[OUTREACH_DONE:<shortId>]`，8 位十六进制 `shortId`）与群内护栏都在服务器端强制执行。`group_policy.json` 中的 `strict_workorder` 决定工作单是三段严格校验还是默认通用 `body`。

---

## 权限与信任模型

- **以你的用户身份运行**（不是 root，也不需要 root）。
- **能做什么**：通过本地 API 把标记为 `pasted` 的消息发进 bot 的私聊/群聊并唤醒 bot；读取宿主 SQLite 数据库；读取 `~/.codync/token`。
- **持有 `~/.codync/token` 等价于拥有本地宿主 API 的调用权限**：请按本地凭证保护该文件与 `$CODYNC_HOME` 目录；不要把 token 提交到版本库或暴露给不可信用户。
- **数据库只读**：所有连接使用 `sqlite3.connect("file:<path>?mode=ro", uri=True)`，不会修改宿主数据库。
- **仅与本机通信**：只访问 `http://127.0.0.1:<CODYNC_PORT>`；没有出站网络请求。
- **仅标准库**：不下载第三方依赖，不执行安装期脚本以外的网络行为。
- 服务器会按工作目录识别调用者，拒绝无法确认身份的 `reach` / `reach_self` / `speak_in_group`；群里不允许 `@all` / `@everyone` / `@所有人`，必须点名一个成员。

---

## 阈值与护栏

**派活链 / 回传侧**：

- **同一目标同时只接一份活**：目标手上还有未交完的活时，再次 `reach` 会被拒绝。
- **锁释放**：工单满 **4 小时** 会释放单活锁（只放锁，不结案；晚到的标记仍然有效）。
- **工单 TTL**：未回传的工单 **24 小时** 后过期清理。
- **超时通知阈值**：自派发起 **30 分钟**仍无完成标记才提醒；若目标的后台 `thread` 还在运行，发一次心跳；若没有在运行的后台 `thread`，则在目标最近一次 `thread` 活动结束满 **180 秒**后发一次带对方原话的卡死告警（没有任何 `thread` 活动记录时在 30 分钟阈值直接告警）。心跳与卡死告警各最多一次、都不结案；不存在 600 秒静默门；回复等待判定使用 **30 秒**回复宽限。
- **回群跟进**：群派活结果回传后，**15 分钟**无回群说明发私聊提醒，**30 分钟**仍未回群时升级为群内一次 `[outreach]` 提醒。
- **完成标记唯一结案**：只有末行带 `[OUTREACH_DONE:<shortId>]` 的回复才是结果；没有标记的回复永远只是中间回复。

**群聊侧（`speak_in_group`）**：

- **投递冷却**：同一投递者默认 **60 秒**（`cooldownSeconds` 可调 0–600，`raw` 不查冷却）。
- **发送频率**：同一 bot **60 秒内最多 10 条**。
- **成环检测**：群里最近 3 个不同发言 bot 加上当前调用者形成 `a → b → c → a` 时拒绝。
- **断路器**：成环后该群关闭 **3 分钟**。
- **无人回应**：**10 分钟内 4 条** bot 发言无人回应时拒绝；人类发言会重新打开门。
- **回群简报配额**：群里没有人类发言时，最多 **3 条**回群简报（可按群策略调整）。
- **不能 @ 所有人**：必须显式点名一个成员，且消息中不能包含 `@all` / `@everyone` / `@所有人`。

---

## `group_policy.json`

位置：`$CODYNC_HOME/outreach/group_policy.json`（安装脚本首次创建为带 `defaults.strict_workorder: false` 与空 `groups` 的文件，以后永不覆盖）。文件缺失或损坏时回退到内置默认值。

结构：

- 顶层可选的 `defaults` 对象：作用于所有群以及私聊/全局调用。
- `groups` 映射：以群 id 或群名称为键，逐字段覆盖 `defaults`。
- 旧版只有 `groups`、没有 `defaults` 的文件仍然兼容。
- 群成员与名册**不在**策略文件中，每次都从宿主实时读取，避免过期副本。

示例：

```json
{
  "version": 1,
  "defaults": {
    "strict_workorder": false,
    "allow_cross_group_reach": false,
    "brief_quota_without_boss": 3,
    "brief_template": "[outreach] @{handle} 后台任务（{name}）已完成，请向群里说明结果，别再派一遍活。",
    "closing_hint_template": "\n\n【outreach 回群提示】本工单源自群「{group}」。如需让该群收到结果，可按下面的路径回群说明一次：\n{mechanism}",
    "closing_nudge_template": "[outreach] @{handle} 「{name}」的结果已交回 {elapsed_min} 分钟，源群尚未收到回群消息。请用 speak_in_group(to=\"{target}\", message=\"<一行触发语>\", waitSeconds=0) 回群说明一次。"
  },
  "groups": {
    "general": {
      "allow_cross_group_reach": false,
      "brief_quota_without_boss": 3,
      "strict_workorder": false,
      "brief_template": "[outreach] @{handle} 后台任务（{name}）已完成，请向群里说明结果，别再派一遍活。"
    }
  }
}
```

字段、默认值与模板占位符：

| 字段 | 默认值 | 含义 / 占位符 |
|---|---|---|
| `briefing_mode` | `"dri"` | 兼容字段；当前实现的是“一条活一个回群声音”的机制（`dri`）。其他值会得到策略警告并回退。 |
| `chief` | `""` | 兼容字段；当前版本未启用。 |
| `allow_cross_group_reach` | `false` | 是否允许在群回合里把活派给群外 bot（默认严格禁止）。 |
| `brief_quota_without_boss` | `3` | 人类未在群里发言时，系统回群简报的配额上限（键名保留兼容）。 |
| `strict_workorder` | `false` | `false`：默认接受非空通用 `body`，也原样接受 legacy `goal` / `context` / `acceptance`；`true`：启用旧的三段严格校验（最小长度、占位词、重复文本等）。 |
| `brief_template` | 见上例 | 自主派活完成后发回源群的系统简报文案。占位符：`{handle}`（目标句柄）、`{name}`（任务号或标题，按 150 字上限裁剪）、`{task_id}`、`{title}`。默认总长上限 150 字符。 |
| `closing_hint_template` | 见上例 | 委托工单结果回传到派活者私聊时附带的回群提示。占位符：`{group}`（源群名/id）、`{name}`（派活者名）、`{target}`（执行方名）、`{mechanism}`（回群路径说明）。 |
| `closing_nudge_template` | 见上例 | 结果回到私聊后超过 30 分钟仍未回群时，发到源群的一次系统提醒。占位符：`{handle}`、`{name}`（标题，裁剪到 40 字符）、`{title}`、`{group}`、`{elapsed_min}`、`{target}`（派活者名）、`{mechanism}`。默认以 `[outreach] @{handle}` 开头，并包含 `speak_in_group` 必需的 `message="<一行触发语>"` 参数；前缀补齐后超过 150 字符会截断到 150。 |

模板保持 `[outreach]` 系统前缀（默认模板已包含）；未知占位符或格式错误会回退到内置默认模板。群触发消息前缀统一为：

- 系统触发（简报、回群提醒）：`[outreach]`
- `speak_in_group` 转发的群消息：`[outreach · <name>]`（无来源时 `[outreach]`；`raw: true` 时不加标记）

---

## 与宿主的耦合及限制

- **数据库**：只读访问 `~/.codync/codync.db` 的 `bots(id, deleted, config)`、`entries(seq, bot_id, kind, turn, created_at, data)`、`kv(k, v)`。`bots.config` 里使用 JSON 约定字段（如 `name`、`description`、`kind == "group"`、`hidden`、`threadOf`）；`thread-*` 行视为后台 thread 而非可寻址 bot。
- **本地 API**：调用 `POST http://127.0.0.1:<port>/api/{send,history,chatCall}`；`tools/codync-set-instructions.py` 额外使用宿主内部 `updateBot` API（非公开稳定契约）。`send` 携带 `pasted`、`clientNonce` 以区分非人类原话并做幂等。派活来源判定读取 `entries` 中的工具调用记录（`thread-*`、群 lane、`tool` 行等约定）。
- **完成标记是强制的**：`work_status` 返回的是 bot 全局任务列表，不是每条工单对应的列表，因此没有标记就无法可靠判断哪条回复属于哪份工单。工具要求每条派发工单都有 8 位十六进制 `shortId`，回复末行必须携带 `[OUTREACH_DONE:<shortId>]`。
- **输出语言**：工具返回的消息与提示以中文为主（面向中文群聊场景），原样透传目标回复；默认模板为中性传输措辞，可通过策略覆盖。
- **阈值经验值**：4h / 24h / 30min / 180s / 15min / 30min 以及群侧阈值是基于实际使用经验设定的默认值，修改前请结合测试与 mutation harness 评估。
- **平台假设**：默认安装流程面向 Linux + `systemd --user` + Antigravity CLI 配置路径；其他 MCP 客户端需手动注册。
- **内部 API 与宿主结构可能变化**：`updateBot`、`history`、`chatCall` 与 SQLite 表结构并非公开稳定契约；升级宿主（尤其非 2.64.3 版本）前先跑 `--preflight` 与测试。
- **非官方项目**：与 Codync / leepokai 无关联。

---

## 模块职责

| 文件 | 职责 |
|---|---|
| `codync-outreach-mcp.py` | MCP stdio 服务器：工具 schema/处理器、宿主 API 客户端、只读 DB 查询、来源判定、群策略读取（含 defaults 与模板）、`preflight`、环境变量解析（`CODYNC_HOME` / `CODYNC_PORT`）。 |
| `codync-outreach-deliver.py` | 回传定时器的一次性执行：发现带标记的最终回复并投回派活者私聊、超时心跳/卡死告警、中性回群提醒与升级。 |
| `codync-outreach-workorder.py` | 通用 `body` / 严格三段校验开关、工单合成、完成标记前缀与解析、默认中性简报/提示模板、任务标题标记。 |
| `codync-outreach-state.py` | 工单文件读写与合并、文件锁、TTL 清理、状态目录与 JSON 原子写入。 |
| `codync-outreach-room.py` | 群聊预算与规则：刷屏/成环/断路器/无人回应/简报配额/`@所有人` 检测与 relay 前缀解析（保留旧前缀读取兼容，新消息统一 `[outreach]` / `[outreach · <name>]`）。 |
| `templates/` | 最小传输 skill（`codync-outreach-skill.md`）与最小通用传输规则（`codync-outreach-rules.md`）；默认不包含团队角色或写作规则。 |
| `examples/team-rules-template.md` | 可选的脱敏团队角色/协作/写作规则参考，安装脚本不安装。 |
| `tools/codync-set-instructions.py` | 通过宿主内部 `updateBot` API 写入 bot 常驻指令段（`--dry-run`、备份、回读确认）。 |
| `ops/` | 安装脚本。 |
| `tests/test-outreach.py` | 规则、标记协议、假宿主流程、工作单默认/严格模式、模板与策略分层、preflight、环境变量覆盖等测试。 |
| `mutation-outreach.py` | 变异测试：逐个还原修复点，确认测试会失败（53 个变异）。 |
| `codync-diy/.github/workflows/ci.yml` | 仓库根 CI：卫生门（扫描整个仓库含 `.github`，检查内部账号/路径与示例名；禁用词模式在运行时解码）、语法检查、安装脚本迁移测试、单元测试、变异测试。 |

---

## 开发与测试

在 `codync-diy` 仓库根目录执行：

```bash
# 语法检查
python3 -m py_compile \
  extensions/outreach/codync-outreach-mcp.py \
  extensions/outreach/codync-outreach-deliver.py \
  extensions/outreach/codync-outreach-workorder.py \
  extensions/outreach/codync-outreach-state.py \
  extensions/outreach/codync-outreach-room.py \
  extensions/outreach/mutation-outreach.py \
  extensions/outreach/tools/codync-set-instructions.py \
  extensions/outreach/tests/test-outreach.py

# 安装脚本语法与旧版迁移测试
bash -n extensions/outreach/ops/install-codync-outreach-mcp.sh
bash -n extensions/outreach/tests/test-installer-migration.sh
bash extensions/outreach/tests/test-installer-migration.sh

# 单元测试（输出 every check passed 表示全部通过）
cd extensions/outreach
python3 tests/test-outreach.py codync-outreach-mcp.py codync-outreach-deliver.py

# 变异测试（预期 53/53 全部被抓住）
python3 mutation-outreach.py

# 版本与预检
python3 codync-outreach-mcp.py --version
python3 codync-outreach-mcp.py --preflight
```

---

## 卸载与回滚

本扩展不修改宿主二进制，回滚只需移除扩展自身安装物：

```bash
# 1. 停止并禁用回传定时器
systemctl --user disable --now codync-outreach-deliver.timer || true
rm -f ~/.config/systemd/user/codync-outreach-deliver.service \
      ~/.config/systemd/user/codync-outreach-deliver.timer
systemctl --user daemon-reload

# 2. 移除安装到用户目录的脚本与规则
rm -f ~/.local/bin/codync-outreach-mcp.py \
      ~/.local/bin/codync-outreach-deliver.py \
      ~/.local/bin/codync-outreach-workorder.py \
      ~/.local/bin/codync-outreach-state.py \
      ~/.local/bin/codync-outreach-room.py \
      ~/.local/bin/codync-set-instructions.py
rm -rf ~/.local/share/codync-outreach
rm -rf ~/.gemini/config/skills/codync-outreach

# 3. 恢复 MCP 配置（或编辑 ~/.gemini/config/mcp_config.json 删除 codync_outreach 条目）
ls ~/.gemini/config/mcp_config.json.bak.*
# cp ~/.gemini/config/mcp_config.json.bak.<timestamp> ~/.gemini/config/mcp_config.json

# 4. 可选：移除状态与本扩展写入的指令（先用备份恢复 bot 指令）
rm -rf ~/.codync/outreach
```

常驻指令若已写入，可用 `~/.codync/instruction-backups/` 中的备份文件恢复对应 bot 的 `description`（再走一次 `updateBot` 或 `codync-set-instructions.py`）。从旧版迁移后如需回滚，先备份当前状态，再部署旧版本并运行旧版安装流程，或按上述步骤移除本扩展安装物。重新安装或恢复后请跑一次 `--preflight`。

---

## 许可

MIT License。见 [LICENSE](LICENSE)。
