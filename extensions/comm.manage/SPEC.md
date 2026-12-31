# comm.manage Spec v0.2.0

**Status: implemented (hardening spec).** 本扩展是 Codync 2.66.1 Claude Code bot 的 **PreToolUse 零转发通信拦截守卫（Interceptor）**：它不代发消息、不拥有 MCP 工具，只读取 Claude Code 的 `PreToolUse` Hook JSON，按四条硬规则返回 `exit 0`（放行）或 `exit 2`（阻断，stderr 回喂给模型作为改写依据）。Claude Code Hooks **只有 `exit 2` 才阻断**（`exit 1` 为非阻断错误）；因此 `hook run` 中所有 `CommError` 与未预期 `Exception` 都统一转换为单行脱敏 stderr 的 `exit 2`。

## 1. 定位与能力边界

- **不是消息发送器**：不调用宿主 `/api/send`、不写 `messages`/`entries` 表、不维护自己的发件箱；只做前置拦截。
- **挂载点**：每个 bot 的 `<workspace>/.claude/settings.local.json` 的 `hooks.PreToolUse`，matcher 固定为 `mcp__chat__send_message|mcp__chat__add_task`。
- **实测 payload（codync-host 2.66.1，隔离测试群）**：
  - `tool_name` = `mcp__chat__send_message`；
  - `tool_input` = `{"to": "bot:<uuid>" | "group:<id>" | "thread:<task-id>" | "user" | [..], "text": "<string>"}`；
  - 完整 Hook 输入另含 `hook_event_name`、`cwd`、`prompt_id`、`tool_use_id`、`mcp_server: {name:"chat", source:"dynamic"}` 等字段；
  - `exit 2` 时宿主不把该调用入队，Claude 会话得到 `PreToolUse:mcp__chat__send_message hook error: ... <stderr>`，模型可当场改写参数并重发。
- **覆盖范围**：只拦截工具调用 `mcp__chat__send_message` 与 `mcp__chat__add_task`。普通助手文本（不是工具调用）的 2000 字节群消息上限、误 `@` 提及等仍由 `bpc.manage` 常驻规则、AM `Stop` Hook 与 `doctor --audit-io` 审计覆盖；`Edit`/`Write`/`Bash` 不在本拦截器范围内。
- **不修改宿主**：不写 `codync.db`、不调宿主 API；运行时只读 profile/manifests、宿主只读 DB（`thread:` 归属解析）与自身状态/审计目录。
- **只读边界**：Rule 1 `[file-fallback]` 是唯一做磁盘存在性/普通文件/SHA-256 校验的规则；Rule 3 的 handle 校验只是轻量语法校验，不做磁盘存在性检查。`[file-fallback]` 路径不限制在 bot workspace 内（`/tmp/...`、`$CODYNC_HOME/shared/inbox/...` 均可）。

## 2. 输入与身份解析

- 启动参数：`--profile`（默认 `$CODYNC_HOME/diy/team_profile.json`）、`--manifests-dir`（默认 profile 同目录 `manifests/`）、`--codync-home`（默认 `$CODYNC_HOME` 或 `~/.codync`）、`--bot <profile member key>`（安装时固化到 hook 命令；`hook run` 省略时可用 payload `cwd` 反查）。
- 调用者身份：`--bot` 必须是 `team_profile.json` 的已知身份（`members` 键、legacy `admin`/`lead`/`workers`/`lenses` 键、runtime 解析出的 admin/lead/worker/lens 身份）；未提供时按 `cwd == <home>/bots/<manifest.deploy.target>/workspace` 或宿主只读 DB 的 `config.cwd` 匹配 manifest，再映射到 manifest id；无法解析一律 fail closed `exit 2`。
- 清单校验：读取 manifests 目录全部 `*.json`，每项必须有非空 `id` 与非空 `deploy.target`，id/target 不可重复；每个 manifest `id` 必须是 profile 已知身份；否则 `exit 2`。
- 复用共享核心：`core/profile.py` 校验 profile（含可选 `comm` 块）并解析 `governance`（`admin`/`lead`/模式）与成员身份；`core/storage.py` 提供路径解析、文件锁、原子写与独占备份；`core/host.py` 提供只读 bot/workspace/thread 归属查询（`connect_ro` 使用 `mode=ro` + `PRAGMA query_only=ON`）。
- **要求**：profile 必须包含可校验的 `blackboard` 块（提供 `blackboard.primary_group`）；缺失或 profile/manifests 损坏时 fail closed `exit 2`。
- **可选 `comm` 配置块**（`team_profile.json`）：只允许 `cooldown_seconds`、`dedupe_window_seconds`、`rate_window_seconds`（有限数字，`0..86400`）与 `max_calls_per_window`（整数，`1..10000`）；未知字段、布尔冒充数字、NaN/Inf、越界或缺失类型均 profile 校验失败（`core/profile.py` 与 schema 一致）。运行时优先级：显式 CLI flag > profile `comm` > 模块默认值。

## 3. 四条硬拦截规则

规则按固定顺序执行；任一规则拒绝即返回 `exit 2`，且前三条规则的拒绝不会写入循环守卫状态。

### 3.1 Rule 1 — UTF-8 字节/字符上限闸门（仅 `mcp__chat__send_message`）

- 阈值：`> 500` 字符 **或** `> 1600` UTF-8 字节。
- 超限消息直接阻断，stderr 要求把全文落文件，并用下列 **可识别回退格式** 重发：
  ```
  [file-fallback] <summary 不超过 400 字符> | <绝对文件路径> | sha256:<64位十六进制>
  ```
- 带 `[file-fallback]` 标记的消息（无论长短）都会执行校验：
  - 整条回退消息本身必须 `<=500` 字符且 `<=1600` UTF-8 字节；
  - 必须包含非空摘要（去掉标记/路径/sha256 后仍有意义字符），摘要部分 `<=400` 字符；
  - 必须包含至少一个绝对路径 token 与一个 64 位十六进制 sha256 token；
  - 绝对路径经 `core.storage.resolve_path_checked` 解析后必须是**已存在的普通文件**，实时计算 SHA-256，必须与消息中的某个 sha256 完全一致（大小写不敏感）；
  - 路径缺失、非普通文件、不可读、sha256 不匹配、缺摘要、缺路径/哈希、摘要超长均给出确定性原因并阻断。
  - **路径范围**：不限制在 bot workspace 内；`/tmp/...`、`$CODYNC_HOME/shared/inbox/...` 等绝对路径均可，只要满足普通文件 + SHA-256 校验。
- 不含 `[file-fallback]` 且不超限的普通短消息不受 Rule 1 影响。**只有 Rule 1 做磁盘存在性校验。**

### 3.2 Rule 2 — MBE 角色路由与跨群隔离（仅 `mcp__chat__send_message`）

- `to` 可为非空字符串或非空字符串数组；逐 target 校验，任意一个失败即阻断：
  - `user`：允许；
  - `group:<id>`：仅允许 `id == profile.blackboard.primary_group`；其他群一律阻断（`cross_group`）。`primary_group` 未配置时所有 group target 阻断；
  - `bot:<id>`：要求 id 非空不含空白；必须是 manifests 声明的 team bot `deploy.target`，否则阻断（`unknown_target`，外部/跨群 bot 隔离）；不允许发给调用者自己的 bot（`self_target`）；
  - `thread:<task-id>`：要求 task id 非空。通过 `core/host.py` 的只读 `resolve_thread_owner(db_path, id)` 在 `$CODYNC_HOME/codync.db` 解析归属（`thread_archive` 的 `task`/`thread`/`bot`/`data`、`parked_threads` 的 `id`/`bot`/`config`、`bots` 的 thread 行 `config.threadOf`；同时支持 task id 与 `thread-` 前缀 thread id；缺失表/缺失 DB 优雅视为 unresolved）：
    - 群证据（`thread_archive.data.chat.group.id`，以及 parked config 中的 `chat.group`/`group.id`；`threadOf` 指向 `kind=="group"` 的 bots 行也视为群归属）**权威优先**：同一线程出现群证据时忽略 bot/agent 证据（群来源归档行 `bot` 为执行 agent，parked `threadOf` 为 agent，不得误判冲突）。恰好一个群 id 时按 `group:` 规则处理：非 `primary_group` 一律 `cross_group`（**已知跨群无升级标记豁免**）；`primary_group` 放行。
    - 无群证据时收集 bot 归属（`thread_archive.bot`、`parked_threads.config.threadOf` 回退 `parked_threads.bot`、`bots` thread 行 `config.threadOf`）；恰好一个 bot id 时：若为调用者自己的 bot（caller 的 manifest target），放行（自己的 thread，不触发 self-target）；否则必须存在于 manifest `by_target`（否则 `unknown_target`），并按 `bot:` 相同规则做 MBE admin 路由检查。
    - 任一匹配行 JSON 畸形、多个不同群 id、多个不同 bot id、缺失/歧义/无法解析的归属：视为 unresolved，**fail closed**（`thread_ownership`），除非文本含显式升级标记，或归属正是调用者自己的 thread。
  - 其他形式：阻断（`invalid_target`）。
- MBE 角色路由：当 profile 派生 `mbe_with_lead`（存在唯一 lead）且 recipient（`bot:` 目标或 `thread:` 归属 bot）是 `governance.admin`、caller 不是 admin 时，阻断常规 admin 直达（`role_routing`），要求改发 lead 或同伴；仅当文本包含以下任一显式升级标记时放行：`ESCALATE`、`BLOCKED_FOR_HUMAN`、`HANDOFF`、`CROSS_GROUP_CONFLICT`、`CROSS_COMPANY_CONFLICT`、`IRREVERSIBLE`（词边界、大小写不敏感）。`single_admin` 模式下无此限制；admin 作为 caller 不受限；已知 `cross_group` 不因升级标记放行。

### 3.3 Rule 3 — 结构化委派最小 handle 校验（仅语法校验）

- `mcp__chat__add_task`：
  - `title`：非空字符串，`<=300` 字符，不含控制字符；
  - `brief`：非空字符串，`<=50000` 字符，不含 NUL，合法 UTF-8；
  - 具体 handle：提供 `folder` 时必须是非空、`<=1000` 字符、无控制字符/NUL、无 `..` 段的绝对路径；**不做磁盘存在性/目录类型检查**（不存在的绝对路径或普通文件路径均按语法放行，仅相对路径/`..`/控制字符等语法问题阻断）；省略 `folder` 时 `brief` 必须包含绝对路径 token 或 40/64 位十六进制 SHA token；否则阻断（`delegation_handle`）。
- `mcp__chat__send_message` 的结构化委派文本：若文本出现 `task_id` 键（`task_id`/`task id`/`task-id`/`taskId`，大小写不敏感，键可带双引号或单引号，分隔符 `:` 或 `=`；如 `"task_id":`、`'task_id':`、`"taskId":`、`task_id=`；含 `\u0074ask_id` 等 JSON 转义键）则视为结构化委派：
  - 尝试提取平衡的嵌入 JSON 对象（字符串/转义感知），`json.loads` 后递归查找规范化键名为 `taskid` 的 dict（含嵌套/双重编码 JSON 字符串）；提取 `task_id` 与 `goal`；文本本身与解析出的 JSON 字符串值（含 `\u002f` 等转义解码后的路径）都参与 handle 检测；
  - 检测到双引号 `task_id` 键（含转义解码后）但 JSON 无法有效解析或不完整 → 直接阻断（`delegation_handle`，malformed double-quoted JSON fail closed）；
  - 非 JSON 文本按正则提取带引号/不带引号值；
  - 必须同时满足：非占位符的非空 `task_id` 值（拒绝空值、`-`、`?`、`tbd`、`todo`、`none`、`null`、`n/a`、`task_id`）；有意义的非占位符 `goal`；全局句法 handle（绝对路径 token 或 40/64 位十六进制 SHA token）；占位符/缺失/歧义即阻断（`delegation_handle`）。
  - **无磁盘检查**：结构化委派中的 `/work/...` 等路径仅做句法匹配，不要求存在。
- 不含 `task_id` 键的普通 `send_message` 不触发结构化委派校验。

### 3.4 Rule 4 — 循环 / 冷却 / 速率守卫

- 状态目录：默认 `$CODYNC_HOME/comm.manage/state`（可用 `--state-dir` 覆盖），目录权限 `0700`；状态文件 `guard-state.json`（`0600`），锁文件 `guard-state.lock`（`0600`）；状态读写全程持有 `core.storage.file_lock`（超时 `5s`），更新使用 `core.storage.atomic_write_bytes` 原子落盘。
- 状态 schema：`comm.manage/guard-state/v1`，严格只允许 `{"schema":"comm.manage/guard-state/v1","events":[...]}`；每个 event 只允许 `{"ts": number, "caller": str, "tool": guarded tool, "targets": [str], "hash": 64-hex}`。JSON 损坏、schema/字段/类型错误、状态文件或目录为符号链接/非普通文件/非目录、锁超时、路径逃逸均 fail closed `exit 2`，绝不覆盖损坏状态。
- 默认参数（可用 profile `comm` 块覆盖，显式 CLI flag 再覆盖 profile）：
  - **重复循环**：同 caller + 同 tool + 同 target 列表 + 同内容哈希（`send_message.text` 的 SHA-256，或 `add_task` 的 title/brief/folder 规范 JSON 哈希）在 `60s` 内重复出现 → 阻断 `loop_duplicate`；
  - **按 target 冷却**（仅 `send_message`）：同 caller 对任一重叠 target 在 `0s` 内再次发送 → 阻断 `cooldown`（默认关闭）；
  - **速率限制**：同 caller 在 `60s` 窗口内达到 `12` 次受守卫调用 → 阻断 `rate_limit`（同回合发往多个不同 target 的正常并行调用允许）。
- 仅放行的调用写入事件；被 Rule 1–3 阻断的调用不消耗速率窗口。超时窗口外的旧事件在下次写入时清理（保留上限至少 `3600s`）。
- **统计语义（P2-2）**：Rule 4 只统计**通过本 Hook 校验**的调用次数，不代表宿主确认入队/发送成功；本拦截器不回读/回写宿主入队结果（无 host-result writeback）。
- 配置校验：profile `comm` 块与 CLI 值都要求有限非负数字（`<=86400s`）与整数 `1..10000`；非法值（含 NaN/Inf/布尔/字符串）在 `hook run` 中按 `CommError` → `exit 2` fail closed。

## 4. Hook 安装、卸载与状态（`hook install|uninstall|status`）

- 复用 `wt hook install` 的 workspace `.claude/settings.local.json` 管线：
  - 只修改 `hooks.PreToolUse`；保留 `env`、其他顶层字段、`PostToolUse`/`Stop`、以及已有 AM `am hook-dispatch` 条目或其他非 comm 条目；
  - 识别并替换既有 comm.manage handler（command 同时含 `comm_manage.py` 且含 ` hook `）；追加一条 `{"matcher":"mcp__chat__send_message|mcp__chat__add_task","hooks":[{"type":"command","command":"<python> -I <comm_manage.py> hook run --bot <key> --profile <abs> --manifests-dir <abs> --codync-home <abs>"}]}`（**必须包含 `--codync-home <解析后的绝对路径>`**）；
  - **备份**：修改已存在的 settings 前，先通过 `core.storage.atomic_exclusive_backup(path, original_bytes, mode=0o600)` 写入 `settings.local.json.bak.<UTC timestamp>`（0600，独占不覆盖，内容为原始字节）；文件不存在或内容未变化时**不写盘、不建备份**；原子写入权限 `0600`；文件是符号链接、非对象 JSON、`hooks` 非对象时 fail closed（exit 1）。
- `hook uninstall`：只移除 comm.manage PreToolUse handler，保留 AM `am hook-dispatch`/其他非 comm hooks（含混合 entry 中的其他 handler）与全部其他配置；内容未变化或 settings 不存在时**不写盘、不建备份**（状态 `unchanged`/`missing`，退出码 0，幂等）；需要移除时先 `atomic_exclusive_backup(..., mode=0o600)` 备份原始字节再原子 `0600` 写入（状态 `removed`）。
- 目标解析：`--all` 使用 manifests 全部 bot；`--bot TARGET`（可重复）接受 manifest id、manifest `deploy.target` uuid，或宿主只读 DB 中的 bot id/精确名称（需唯一）。workspace 优先取宿主只读 DB 的 `config.cwd`（必须为目录），否则回退 `<home>/bots/<deploy.target>/workspace`（必须为目录）；无法解析 exit 2。
- `hook status` **严格只读**（不写文件、不建备份、不写审计）：报告 `installed`、`valid`、`events: {"PreToolUse": bool}`、`missing_events`、`problems`。对已安装 handler 的 command（`shlex.split` 安全解析）校验：
  - 脚本路径 token 存在且为普通文件；
  - `--bot` 存在且等于目标 profile key；
  - `--profile` 存在、可读且可由 `load_team_profile` 加载；
  - `--manifests-dir` 存在、可读且可由 `_load_manifests` 加载；
  - `--codync-home` 存在且解析后等于解析后的当前 `$CODYNC_HOME`（旧命令缺少该 flag 视为 invalid）。
  - 未安装 → `status=missing` exit 1；已安装但 `problems` 非空 → `status=invalid` exit 1；全部通过 → `status=installed` exit 0。`--json` 输出机器可读结果（含 `problems`）。
- 输出：`comm hook install|status: ...`；`comm hook uninstall: target=... status=... path=...`（JSON 模式返回 `{"action": ..., "bots": [...]}`）。

## 5. 最小 block-count 审计日志

- 每次 `hook run` 的**受守卫决策**（放行与阻断，含错误）尽力向 `$CODYNC_HOME/comm.manage/audit.log` 追加一行 JSONL（目录 `0700`，文件 `0600`，`O_APPEND`，不跟随符号链接；父路径为解析后的 `home`，不使用 `--state-dir`）：
  ```json
  {"ts": 1767225600.123, "caller": "dev1", "rule": "allow", "blocked": false}
  ```
- 字段**严格仅** `ts`（epoch 数值）、`caller`（字符串；无法解析时为 `"unknown"`）、`rule`（字符串）、`blocked`（布尔）四个；不包含消息文本、targets、payload、错误消息或其他字段。
- `rule` 取值：放行 `"allow"`；阻断为对应 `Blocked.rule`（如 `byte_limit`、`role_routing`、`thread_ownership`、`loop_duplicate`、`payload` 等）；`CommError` 为 `"error"`；未预期异常为 `"internal_error"`。
- **尽力而为**：审计目录/文件为符号链接或非普通文件、打开/写入/fsync 失败等任何错误都被吞掉，绝不改变放行/阻断决定、绝不打印 traceback；非受守卫 tool/event（直接 exit 0）不写审计。

## 6. 退出码与错误输出

| 退出码 | 含义 |
|---|---|
| `0` | `hook run` 放行（含非目标 tool/event）；install/status/uninstall 成功（uninstall `missing`/`unchanged` 幂等成功）；status 全部已安装且有效 |
| `1` | install/uninstall/status 确定性 settings 错误（符号链接/非普通文件/非法 JSON/结构错误）；status 发现缺失或 `problems`（`invalid`） |
| `2` | `hook run` 被四条规则之一阻断或任何 `CommError`/未预期 `Exception`（fail closed）；install/uninstall/status 无法解析目标或 workspace |

- `hook run` 成功时 stdout 必须为空；阻断/错误仅向 stderr 输出**单行**（CR/LF/控制字符/空白折叠为空格，无 traceback）：
  - 阻断：`comm.manage blocked (<rule>): <single-line message>`
  - `CommError`：`comm.manage error: <single-line message>`（`hook run` 中一律 `exit 2`）
  - 未预期 `Exception`：`comm.manage error: unexpected hook failure (<ExceptionType>)`（不包含异常消息，避免泄露敏感内容；`exit 2`）
- 非 `hook run` 子命令的 `CommError` 保留原 `error.code`；未预期异常在非 hook run 路径保持原行为（不吞掉）。

## 7. 不变量

- 零转发：本扩展代码不包含任何发送消息、调用宿主 API 或写宿主 DB 的路径；`core/host.py` 的 `resolve_thread_owner` 使用 `connect_ro`（`mode=ro` + `PRAGMA query_only=ON`）只读访问。
- 先校验后记账：Rule 1–3 失败不写状态；Rule 4 的读取-判断-追加-清理在同一文件锁内完成。
- 相对路径/符号链接/损坏状态 fail closed；状态目录与文件、审计目录与文件位于公开仓库之外（默认 `$CODYNC_HOME/comm.manage/`）。
- 规则文本中的所有错误消息都包含足够明确的改写指引（文件回退格式、路由目标/升级标记、thread 归属解析说明、委派 handle 字段、等待秒数），供模型当场修正。
- 磁盘存在性/文件 SHA 校验只存在于 Rule 1 `[file-fallback]`；Rule 3 handle 与 `add_task.folder` 仅做轻量语法校验。
