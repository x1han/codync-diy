# comm.manage

**Status: 0.2.0 hardening spec implemented.** `comm.manage` 是 Codync 2.66.1 Claude Code bot 的 **PreToolUse 零转发通信拦截守卫（Interceptor）**。它不发送、不转发、不代发任何消息，只作为 Claude Code `PreToolUse` Hook 读取原生 `mcp__chat__send_message` / `mcp__chat__add_task` 的 `tool_input`，按四条硬规则放行（exit 0）或阻断（exit 2，stderr 回喂给模型要求当场改写重发）。

实测协议（codync-host 2.66.1 隔离测试群）：`tool_name = mcp__chat__send_message`，`tool_input = {"to": "...", "text": "..."}`；Claude Code Hooks 只有 `exit 2` 才阻断（`exit 1` 非阻断），Hook `exit 2` 使宿主不入队该请求，Claude 会话收到 `PreToolUse:mcp__chat__send_message hook error: ...` 并成功改写重发。`hook run` 中所有 `CommError` 与未预期异常都统一转成单行脱敏 `exit 2`，不会泄漏 traceback。

完整规范见 [`SPEC.md`](SPEC.md)。

## 四条硬规则（v0.2.0）

1. **UTF-8 字节/字符上限闸门**（`send_message`）：超过 **500 字符** 或 **1600 UTF-8 字节** 直接阻断；回退消息必须使用可识别格式
   `[file-fallback] <summary <=400 chars> | <absolute file path> | sha256:<64-hex>`，
   且整条回退消息本身不超过 500 字符/1600 字节；Hook 会实时读取该路径、校验是普通文件并比对磁盘 SHA-256。**只有此规则做磁盘存在性校验**；回退路径不限制在 bot workspace 内（`/tmp/...`、`$CODYNC_HOME/shared/inbox/...` 均可）。
2. **MBE 角色路由与跨群隔离**（`send_message`，复用 `core/profile.py` 与只读 `core/host.py`）：
   - `group:<id>` 只允许 `blackboard.primary_group`；其他群阻断（`cross_group`）；
   - `bot:<id>` 必须是 manifests 声明的 team bot；未知/外部 bot 阻断（`unknown_target`）；禁 self-target；
   - `thread:<task-id>` 通过 `core/host.py::resolve_thread_owner` 只读解析 `$CODYNC_HOME/codync.db`（`thread_archive` / `parked_threads` / `bots`，群证据权威优先）：群归属套用 `group:` 跨群规则；bot 归属若是自己的 thread 直接放行，否则按 `bot:` 的 manifest/角色路由规则；归属缺失/歧义/JSON 畸形 fail closed（`thread_ownership`），仅调用者自己的 thread 或显式升级标记可放行；已知跨群无升级标记豁免；
   - `mbe_with_lead` 下非 admin 向 admin 的常规调用（含 thread 归属 admin）阻断（`role_routing`），只有带显式升级标记（`ESCALATE` / `BLOCKED_FOR_HUMAN` / `HANDOFF` / `CROSS_GROUP_CONFLICT` / `CROSS_COMPANY_CONFLICT` / `IRREVERSIBLE`）才放行。
3. **结构化委派最小 handle 校验（仅轻量语法校验，无磁盘存在性检查）**：
   - `add_task`：必须有非空 `title`、非空 `brief`（goal），以及具体 handle（`folder` 必须是无 `..`/控制字符的绝对路径语法，不检查存在/是否目录；或 `brief` 中包含绝对路径 / 40 或 64 位 SHA）；
   - `send_message` 文本带 `task_id`/`task id`/`taskId` 键（可带引号，`:` 或 `=`）时：支持嵌入 JSON 对象解析（递归、字符串/转义感知、解码转义路径）与普通引号值；必须有非占位符 `task_id`、有意义非占位符 `goal`、绝对路径或 40/64 位 SHA；带双引号 `task_id` 的 JSON 畸形或不完整直接 fail closed。
4. **循环 / 冷却 / 速率守卫**（复用 `core/storage.py`）：
   - 状态：`$CODYNC_HOME/comm.manage/state/guard-state.json`（`comm.manage/guard-state/v1`，`0600`，目录 `0700`，`file_lock` + `atomic_write_bytes`）；
   - 默认：相同内容重复 `60s` → `loop_duplicate`；同 caller 同 target `0s` 冷却（默认关闭）→ `cooldown`；同 caller `60s` 内 `12` 次受守卫调用 → `rate_limit`；
   - 默认值可被 `team_profile.json` 的 `comm` 块覆盖（schema 与 `core/profile.py` 校验：秒数 `0..86400`，次数整数 `1..10000`），显式 CLI flag 优先于 profile；
   - 状态/配置损坏/符号链接/锁超时 fail closed exit 2；被 Rule 1–3 阻断的调用不写状态；Rule 4 统计的是通过 Hook 的调用次数，不代表宿主已入队（无 host-result writeback）。

## 审计日志

每次受守卫 `hook run` 决策（放行/阻断/错误）尽力追加一行 JSONL 到 `$CODYNC_HOME/comm.manage/audit.log`（目录 `0700`、文件 `0600`、`O_APPEND`、不跟随符号链接），字段严格仅：

```json
{"ts": 1767225600.123, "caller": "dev1", "rule": "allow", "blocked": false}
```

不记录消息文本、targets 或 payload；`caller` 无法解析时为 `"unknown"`；`rule` 为 `"allow"` / 阻断规则名 / `"error"` / `"internal_error"`。审计写入失败（含符号链接/非普通文件/IO 错误）被静默吞掉，绝不改变放行/阻断决定或产生 traceback。

## 用法

统一入口为 `codync-diy comm ...`（也可直接运行 `python3 extensions/comm.manage/comm_manage.py ...`）：

```bash
# 运行时 PreToolUse 入口（Claude Code 调用；stdin 为 Hook JSON）
python3 extensions/comm.manage/comm_manage.py hook run \
  --bot dev1 --profile /path/team_profile.json \
  --manifests-dir /path/manifests --codync-home /path/.codync < hook-payload.json

# 安装 / 卸载 / 检查每个 bot workspace 的 PreToolUse 条目（保留既有 AM/其他 hooks）
codync-diy comm hook install --all --profile ... [--manifests-dir ...] [--codync-home ...] [--json]
codync-diy comm hook install --bot dev1 --bot dev2 --json
codync-diy comm hook uninstall --bot dev1 [--json]
codync-diy comm hook status --all --json
```

- `hook install` 向 `<workspace>/.claude/settings.local.json` 追加/刷新一条 `PreToolUse` 条目：
  - `matcher`: `mcp__chat__send_message|mcp__chat__add_task`
  - `command`: `<python> -I <comm_manage.py> hook run --bot <manifest-id> --profile <abs> --manifests-dir <abs> --codync-home <abs>`
  - 修改已存在文件前先写 0600 独占备份 `settings.local.json.bak.<UTC timestamp>`；只在内容变化时原子写入 `0600`（新文件/未变化不写盘不建备份）；保留 `env`、其他顶层字段、`PostToolUse`/`Stop` 及 `am hook-dispatch` 等既有条目；重复安装幂等（`unchanged`）。
- `hook uninstall` 只移除 comm.manage PreToolUse handler（保留 AM/其他 hooks 与配置；含混合 entry 中的其他 handler）；幂等，未变化或不存在时不写盘不建备份，需要移除前先备份原始字节。
- `hook status` 严格只读：校验脚本路径存在、`--bot` 与目标 profile key 一致、`--profile`/`--manifests-dir` 可加载、`--codync-home` 存在且匹配解析后的 home；报告 `problems`，缺失（`missing`）或无效（`invalid`）exit 1，全部有效 `installed` exit 0。
- `hook run`：非目标 tool/event 直接 exit 0；目标 tool 被任一规则拒绝或任何错误 exit 2 并输出确定性单行 stderr；成功时 stdout 为空。
- 门控阈值可用 `--cooldown-seconds` / `--dedupe-window-seconds` / `--rate-window-seconds` / `--max-calls-per-window` / `--state-dir` 覆盖；未给出 CLI flag 时使用 profile `comm` 块，再回退默认值。
- `team_profile.json` 可选块示例：

```json
"comm": {
  "cooldown_seconds": 0,
  "dedupe_window_seconds": 60,
  "rate_window_seconds": 60,
  "max_calls_per_window": 12
}
```

## 目录

| 路径 | 内容 |
|---|---|
| [`SPEC.md`](SPEC.md) | 规范：payload、四条硬规则、thread 归属、审计、状态 schema、安装/卸载/状态管线、退出码与不变量 |
| [`comm_manage.py`](comm_manage.py) | 纯标准库实现（`hook run` / `hook install` / `hook uninstall` / `hook status`） |
| [`tests/test_comm_manage.py`](tests/test_comm_manage.py) | 离线单测（临时 profile/manifests/workspace/state/宿主 SQLite；32 个测试） |
| [`tests/mutation-comm-manage.py`](tests/mutation-comm-manage.py) | 变异测试（54 个种子故障全部必须被测试捕获） |

## 测试

```bash
python3 -m unittest discover -s extensions/comm.manage/tests -v
python3 extensions/comm.manage/tests/mutation-comm-manage.py
```

## 边界说明

- **只拦截工具调用**：`mcp__chat__send_message` 与 `mcp__chat__add_task`。普通助手群文本（不是工具调用）的超长/误 `@` 仍由 `bpc.manage` 常驻规则、AM `Stop` Hook 与 `codync-diy doctor --audit-io` 审计覆盖；`Edit`/`Write`/`Bash` 不在本拦截器范围。
- **零转发**：不调用宿主 API、不写宿主 DB、不发送消息；`thread:` 归属解析只读（`mode=ro` + `PRAGMA query_only=ON`）。
- 依赖共享 `core/profile.py`（含可选 `comm` 块 schema/校验）、`core/storage.py`、`core/host.py`；需要 profile 带 `blackboard.primary_group` 与 manifests（`id` + `deploy.target`）。所有非确定性/损坏状态 fail closed。
- **磁盘检查边界**：仅 Rule 1 `[file-fallback]` 校验普通文件与 SHA-256；Rule 3 的 `add_task.folder` 与结构化委派 handle 只是语法校验，不检查路径是否存在。Rule 4 统计的是通过 Hook 的调用次数，非宿主确认入队。
