# `core/board.py` 状态机规格（v3 + v0.4.0 协作层）

- **状态**：已批准并实现（MVP + v0.4.0 广义协作层）
- **日期**：2026-12-19（v0.4.0 在 v3 状态机之上增加团队 profile/治理、任务控制、取消 fence、`ARTIFACT_REVISED`、lens 审阅/直接补丁、高速协作 runner 与 phase 崩溃恢复；不改变既有六状态语义）
- **范围**：`agent-blackboard` 的共享黑板、状态迁移、轮次与熔断、门禁/复验结果的确定性落盘、单层父子 fan-in 聚合，以及可选的广义协作控制层。不包含 LLM 调用、网络调用、聊天平台 SDK；不依赖 `codync-outreach` 源码。
- **配套契约**：
  - `schema/spec.schema.json`（Spec，1.1.0）
  - `schema/artifact.schema.json`（Handoff Artifact，1.0.0）
  - `schema/verdict.schema.json`（Verdict，1.0.0）
  - `schemas/team-profile.schema.json`（仓库根共享 Team Profile，`bpc.manage/v1`；由 `bpc.manage`、`blackboard` 与根投影共同消费的唯一 profile Schema）
  - `core/schemas/state.schema.json`（Task State，1.0.0）
  - `core/schemas/history-event.schema.json`（History Event，1.1.0，新增 `ARTIFACT_REVISED`）

---

## 1. 设计铁律

1. **单一事实源**：任务的全部定义、产物句柄、门禁/复验结论、状态与历史都落盘在黑板目录（Filesystem）；代码本身在 Git。下游读文件和 Git diff，不靠聊天转述。
2. **句柄传递**：跨阶段只传轻量句柄（`task_id` / `artifact_id` / `verdict_id` / `attempt_id` / 文件路径 / `base_commit` / `commit_sha`）。长文本、日志、diff 不入 JSON 正文，只留路径（附 `sha256`）。
3. **确定性状态机**：`core/board.py` 只做本地文件读写 + 校验 + 状态迁移，无 LLM、无网络。相同输入序列必然得到相同状态；时间戳与 ID 生成通过可注入 clock/id 源保证测试确定性。
4. **事件驱动**：门禁/复验结果一产生就写入黑板并立即迁移状态；不轮询聊天记录，不靠模型回复“收到/已派发”。
5. **失败闭环**：门禁/复验 `1=BLOCK` 自动打回重试；同一任务连续失败轮数 `failed_rounds` 达到阈值 `max_failed_rounds`（MVP 默认 2）由机械熔断转 `BLOCKED_FOR_HUMAN`；`2=UNDECIDABLE` 直接交给人类决策。人类只在 `DONE` / `BLOCKED_FOR_HUMAN` 收到一条 ≤150 code point 简报。
6. **隔离与不可变**：门禁命令在干净的 `commit_sha` 工作树里跑；独立复验在只含 Spec + diff + 干净树的沙箱里跑，看不到黑板目录/开发者上下文。Spec 在首次派发时被哈希钉住；Artifact、Verdict、History、Log 一律只追加，不覆盖、不修改。
7. **零共享源码**：本规格与实现不引用 `codync-outreach`；人类通知通过 `adapters/base.py` 的薄接口注入（core 不 import adapters）。
8. **隔离信任声明（MVP）**：本 MVP 的隔离是**进程/文件系统布局层面的信任边界**，不是容器或 OS 级强制隔离。协调器（dispatcher + board）是唯一写黑板进程；adapter/subagent 必须只在协调器提供的仓库、干净树或复验沙箱内工作，不读取黑板目录与其它任务。`git archive` 沙箱不包含 `.git`、黑板文件、开发者自述（`artifact.summary` 不进入沙箱，也不传给 CLI verifier stdin）；`core/dispatcher.py` 用受控临时目录并清理。若需要强对抗隔离，部署方应替换为容器/只读挂载等执行环境。

---

## 2. 黑板目录布局

`Board(root=None, *, project=None, clock=None, id_source=None, lock_timeout=30.0)`：

- 显式 `root` 优先并原样使用。
- 否则 project 选择顺序：构造参数 `project` > 环境变量 `AGENT_BLACKBOARD_PROJECT` > 由当前工作目录派生 `<sanitized cwd basename>-<sha256(abs cwd)[:8]>`。
- project 仅保留 `[A-Za-z0-9._-]`（其它字符替换为 `-`）；清洗后为空、`.` 或 `..` 时回落为 `default`。
- 默认根目录：`~/.agent-blackboard/boards/<project>/`。
- `create_task` 拒绝 `board_root.resolve().is_relative_to(spec.workspace.repo_root.resolve())`，避免把黑板写进任务仓库。

布局：

```
<board_root>/
├── tasks/
│   └── <task_id>/
│       ├── spec.json                      # Spec 契约（规范化 JSON；SPEC_READY 后只读）
│       ├── state.json                     # {"seq":N,"history_head_hash":H,"state":{...}}
│       ├── history.jsonl                  # 唯一权威追加日志（哈希链；一行一个事件）
│       ├── artifacts/
│       │   └── round-<NNN>/<artifact_id>.json
│       ├── verdicts/
│       │   └── round-<NNN>/<verdict_id>.json
│       ├── logs/
│       │   └── round-<NNN>/<attempt_id>/<check_id>.log
│       ├── cancelled.json                 # 可选取消 fence（supersede/人工取消）
│       ├── control.json                   # 可选协作控制面（存在 collab/marker.json 时必需）
│       ├── control-history.jsonl          # 控制面哈希链事件
│       ├── collab/
│       │   ├── marker.json                # 控制面初始化标记（先于 control.json 写入）
│       │   └── round-<NNN>/phase.json     # 高速协作 phase 状态（及 revised-artifact.json）
│       ├── reviews/round-<NNN>/           # lens 输出与 bundle.json
│       └── patches/round-<NNN>/           # 直接补丁文件
└── locks/
    ├── _create.lock                       # 串行化 create_task 的 ID 预留/唯一性检查
    └── <task_id>.lock                     # 每任务独立文件锁（不跨任务持锁）
```

- 目录/文件全部 UTF-8 无 BOM、LF 换行（JSON 与 JSONL 文本）。仓库根 `.gitattributes` 固定文本文件 LF；CI 检查无 CRLF/BOM。
- `<NNN>` 是三位补零的轮次号（`001`、`002`…）。
- 同一 `task_id` 的目录创建是原子操作（`os.mkdir`），创建成功即代表任务存在；不提供硬删除 API。MVP 不做垃圾回收。
- 每个任务独立锁文件；两个并行任务互不阻塞。
- `logs/` 按 `attempt_id` 隔离；同一 attempt 崩溃重跑时日志追加而不是覆盖，Verdict 记录日志句柄与当时 `sha256`。

---

## 3. 数据契约与校验

`board.py` 在写入任何对象前，必须按对应 schema 的同等约束校验（拒绝未知字段、错误类型、越界值、非 UTC 时间戳、不可能日历日期）。运行时只依赖 Python 3 标准库；测试用 `jsonschema` 校验落盘文件。

| 对象 | Schema | 何时校验 | 关键不可变/一致性约束 |
|---|---|---|---|
| Spec | `schema/spec.schema.json`（1.1.0） | `create_task` / `update_spec` | `schema_version/task_id/workspace/created_at/parent_task_id/child_task_ids` 创建后不可改；首次 `DISPATCH` 时计算并记录 `spec_sha256`；之后哈希不匹配 `IntegrityError`；可选 `gate_git_metadata` 布尔默认 `false`（门禁沙箱默认无 `.git`，`true` 时见 §6） |
| Handoff / Artifact | `schema/artifact.schema.json`（1.0.0） | `submit_artifact` | `task_id` 匹配；`round` 等于当前轮次；`workspace.repo_root` 按 `os.path.abspath` 等于 Spec；`base_commit` 等于 Spec；`commit_sha != base_commit`；`artifact_id` 在 task 内唯一；`changed_files` 路径唯一且规范化 |
| Verdict | `schema/verdict.schema.json`（1.0.0） | `record_verdict` | `task_id`、`artifact_id`、`round`、`attempt_id` 与当前待判决对象一致；`stage` 与当前状态匹配；`exit_code` 与 `result` 一致；`verdict_id` 在 task 内唯一；verify 必须带 `producer_session_id`；Gate/Verify 聚合一致性见 §3.4 |
| State | `core/schemas/state.schema.json`（1.0.0） | 每次状态生成/加载 | 21 个字段全部必填，`schema_version="1.0.0"`；终态必须有 `finished_at` 与 `notification`，非终态三者为空 |
| History Event | `core/schemas/history-event.schema.json`（1.1.0） | 每次追加/加载 | 内嵌迁移后完整 `state` 快照，哈希链 `prev_hash -> entry_hash`；含 `ARTIFACT_REVISED` |
| Team Profile | `schemas/team-profile.schema.json`（`bpc.manage/v1`，仓库根共享层） | 加载/校验 | 单一份共享配置：`organization`/`company`/`companies[]`、`members`（`governance_role` + `capabilities`）或旧 `admin`/`lead`/`workers`/`lenses`；`blackboard` 块（`primary_group`、`quiet_when_human_away`、`terminal_brief_max_chars` 1..150、`lenses` 1..32、`transport` 两个开关必须为 `false`）；admin/lead 唯一、角色/成员标识符全局唯一；`VERDICT_ONLY` 的 `allowed_patch_globs` 必须为空、`DIRECT_PATCH` 必须非空且每项必须属于低风险 allowlist `README.md`/`docs/**`（根 validator、`validate_role_lens` 与 Schema enum 同步强制）；未知字段拒绝，JSON 重复键拒绝 |

### 3.1 ID 归属与唯一性

- `task_id`：**全局唯一**，由 `Board.create_task` 生成（默认 `task-<YYYYMMDD>-<8hex>`，hex 来自可注入 ID 源，非 8 位 hex 时取其 sha256 前 8 位）；也接受调用方传入，但若 `tasks/<task_id>` 已存在则 `ValidationError`。
- `artifact_id` / `verdict_id`：由产物/结论生产者提供，**在同一 `task_id` 内唯一**（不同任务可重复；引用必须带 `task_id` 语境）。重复同 ID 只有在“字节完全一致的幂等重放”时允许，否则 `IntegrityError`。
- `attempt_id`：由 board 在每次进入执行/门禁/复验阶段时确定性生成并写入 state（`att-<task_id>-r<NNN>-develop|gate|verify`）；Verdict 必须带匹配的 `attempt_id`，防止上一轮/上一阶段的迟到结论写进当前状态。

### 3.2 路径规则（规范化 + 机器强制）

- 所有仓库相对路径（`Spec.acceptance_commands[].cwd`、`Artifact.changed_files[].path/old_path`、`Artifact.artifacts[].path`）使用 **POSIX 相对路径**：禁止绝对路径、盘符、反斜杠、`..` 段、`.` 段（仅 `cwd` 允许整体 `.`）、空段/重复斜杠、尾斜杠、NUL；必须等于 `posixpath.normpath` 结果。
- `Artifact.changed_files[].old_path` 仅允许出现在 `change_type="renamed"` 且必填；非 renamed 带 `old_path` 直接拒绝。
- `Verdict.checks[].log.path` 必须是相对任务目录的干净 POSIX 路径；解析使用 `Path.resolve()` 并要求 `target.is_relative_to(task_dir.resolve())` 且不等于任务目录本身（拒绝 symlink 逃逸）；若带 `sha256` 则文件必须存在且字节哈希匹配。
- Windows 下 `changed_files[].path` 同时做 `casefold()` 冲突检查（仅大小写不同视为重复）。
- 冻结边界 glob 模式同样是 POSIX 相对模式，禁止绝对路径/盘符/反斜杠/`..`/空段/未闭合字符类；语义见 §6.1。
- 路径的 Git 规范化：以 Git 路径（POSIX）为准；`changed_files` 的 `path` 与 `old_path` 都参与冻结边界检查。

### 3.3 规范化 JSON 与哈希

所有落盘 JSON/JSONL 的规范化字节为：
`json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"`，UTF-8 无 BOM。`spec_sha256` 是规范化 Spec 字节的 SHA-256；Artifact/Verdict 文件也按同样规范写出，并把 SHA-256 记录在 state/history；加载或重复提交时校验文件字节哈希，发现被篡改 → `IntegrityError`。

### 3.4 Verdict 聚合一致性（board 强制）

`validate_verdict_aggregate(spec, verdict, task_dir)` 在 `record_verdict` 写盘前、以及 `GateRunner` 结果落盘前强制：

- 所有 check 的 `log.path` 必须通过任务目录解析+symlink 逃逸检查；带 `sha256` 时必须与文件当前字节一致。
- `stage="gate"`：
  - `checks` 非空；若首条为合成 check，则 `id` 只能是 `baseline-integrity` 或 `frozen-boundaries`，且必须是唯一 check，顶层 `exit_code` 等于该 check，且该 check 的 `exit_code` 只能是 `1` 或 `2`（合成 check 不允许表示 PASS，防止外部伪造 gate pass）；
  - 否则 `checks[].id` 必须严格等于 `Spec.acceptance_commands[].id` 的前缀（按 Spec 顺序，不能跳、不能重复），不能出现保留合成 id；
  - 第一条非 0 check 之前的 check 必须为 0；顶层 `exit_code` == 第一条非 0 check 的 `exit_code`；全部 0 时顶层必须 0，且 `checks` 必须覆盖全部 Spec 验收命令、全 0。
- `stage="verify"`：`checks` 非空；每条 check 的 `id` 唯一；若存在非 0，顶层 `exit_code` 必须等于第一条非 0；全 0 则顶层必须 0（Verify PASS 不允许夹带非 0 check）。
- 不满足 → `ValidationError`，不写盘、不迁移。

### 3.5 默认值与时间

- Schema 中 `default` 只作文档；`board.py` 在 `create_task`/`update_spec` 显式填充：`cwd="."`、`timeout_seconds=600`、`max_failed_rounds=2`。
- 时间戳严格为 `YYYY-MM-DDTHH:MM:SSZ`（UTC，无小数秒），必须是真实日历时间；格式不匹配或日期非法 → `ValidationError`。可注入 clock 及 `now` 参数均经同规则校验。

### 3.6 State / History 字段

State 字段（全部必填）：`schema_version`, `task_id`, `state`, `seq>=1`, `round>=0`, `failed_rounds>=0`, `max_failed_rounds`（1..10）, `spec_sha256`（可空）, `created_at`, `updated_at`, `round_started_at`（可空）, `active_attempt_id`（可空）, `active_artifact_id`（可空）, `active_artifact_sha256`（可空）, `last_verdict_id`（可空）, `last_verdict_sha256`（可空）, `finished_at`（可空）, `blocked_reason`（可空，1..4000）, `notification`（可空对象：`pending`, `event_id`, `state ∈ {DONE, BLOCKED_FOR_HUMAN}`, `created_at`）, `parent_task_id`（可空）, `child_task_ids`（id 数组，最多 32，唯一）。

History Event 字段：`seq`, `event`, `from_state`（可空）, `to_state`, `round`, `failed_rounds`, `at`, `payload`（对象）, `state`（完整 State 快照，`$ref` state schema）, `prev_hash`, `entry_hash`。事件枚举：
`CREATE, SPEC_UPDATED, DISPATCH, SUBMIT_ARTIFACT, ARTIFACT_REVISED, GATE_PASS, GATE_FAIL, GATE_UNDECIDABLE, VERIFY_PASS, VERIFY_FAIL, VERIFY_UNDECIDABLE, ESCALATE, NOTIFY_ACK, CHILD_BLOCKED`。

### 3.7 状态迁移中 `failed_rounds` 语义

原 v2 的连续失败计数字段在 v3 统一更名为 `failed_rounds`（Schema、state、history、代码、测试全部使用 `failed_rounds`）。首次 `DISPATCH` 时为 0；Gate/Verify 失败（exit=1）每结束一轮递增一次；`*_UNDECIDABLE` 不递增；`VERIFY_PASS` 归零；熔断判断 `decide(failed_rounds, max_failed_rounds)`：`failed_rounds < max_failed_rounds` → `RETRY`，否则 `BLOCK`。

---

## 4. 状态与迁移表

状态严格限定为 6 个，MVP 不新增状态：

```
SPEC_READY → IN_PROGRESS → GATE_CHECKING → VERIFYING → DONE
                    ↑              │            │
                    └──────────────┴────────────┴──→ BLOCKED_FOR_HUMAN
```

### 4.1 统一副作用契约（所有迁移必须满足）

- **进入 `IN_PROGRESS`**（首次 `DISPATCH` 或失败后重试）：清空 `active_artifact_id`、`active_artifact_sha256`；首次 `DISPATCH` 时还清空 `last_verdict_id`/`last_verdict_sha256`。**失败重试时不清空 `last_verdict_*`**：重试后 `last_verdict` 仍指向刚失败的 Verdict（审计用），同时 `active_artifact_*` 已清空。设置 `round_started_at=now`；`active_attempt_id=att-<task_id>-r<NNN>-develop`。
- **进入 `GATE_CHECKING`**：写 Artifact 文件并记录 `active_artifact_id` / `active_artifact_sha256`；设置 `active_attempt_id=att-<task_id>-r<NNN>-gate`；`round_started_at` 保持不变。
- **任何写入 Verdict 的迁移**：先写 Verdict 文件（不可变），再设置 `last_verdict_id` / `last_verdict_sha256`。
- **进入 `VERIFYING`**：设置 `active_attempt_id=att-<task_id>-r<NNN>-verify`；保留 `last_verdict_*`（gate verdict）与 `active_artifact_*`。
- **进入终态 `DONE` 或 `BLOCKED_FOR_HUMAN`**（无论来自 `VERIFY_PASS`、`VERIFY_FAIL` 熔断、`GATE_FAIL` 熔断、`GATE_UNDECIDABLE`、`VERIFY_UNDECIDABLE`、`CHILD_BLOCKED` 还是 `ESCALATE`）：`finished_at=now`；`active_attempt_id=null`；`notification={"pending":true,"event_id":"<task_id>:<seq_new>","state":<新状态>,"created_at":now}`；`DONE` 时 `blocked_reason=null`，`BLOCKED_FOR_HUMAN` 时 `blocked_reason` 必须非空；保留 `active_artifact_*` 与 `last_verdict_*` 作审计。
- **每个迁移/管理事件**：`seq += 1`；`updated_at=now`；写入一条 history 记录（含迁移后完整 state 快照与哈希链字段）。

### 4.2 迁移表

| 当前状态 | 事件 | 守卫 | 下一状态 | 副作用（除 §4.1 统一契约外） |
|---|---|---|---|---|
| （无） | `CREATE` | Spec 校验通过；`task_id` 不存在；父子预留检查通过 | `SPEC_READY` | 写 `spec.json`；`seq=1`；`round=0`；`failed_rounds=0`；`max_failed_rounds=spec.max_failed_rounds ?? 2`；`spec_sha256=null`；`parent_task_id=null` 或给定值；`child_task_ids=[]` 或给定列表；`notification=null` |
| `SPEC_READY` | `SPEC_UPDATED` | 仅 `SPEC_READY`；不可变字段未改 | `SPEC_READY` | 管理事件；写 history（payload 含完整新 Spec + `spec_sha256`）；同步 `max_failed_rounds`；原子写 `spec.json`；`seq += 1` |
| `SPEC_READY` | `DISPATCH` | Spec 可读；`spec_sha256` 为空或等于当前哈希；父任务：所有声明子任务存在且 `parent_task_id` 互相指向 | `IN_PROGRESS` | `round=1`；`spec_sha256=当前 Spec 哈希`；进入 `IN_PROGRESS`；重复 `dispatch` 在 `IN_PROGRESS` 返回当前 state（幂等） |
| `IN_PROGRESS` | `SUBMIT_ARTIFACT` | Artifact 校验通过；`round == state.round`；`repo_root/base_commit` 匹配；父任务：所有子任务 `DONE` | `GATE_CHECKING` | 写 Artifact；设置 `active_artifact_*`；进入 `GATE_CHECKING` |
| `VERIFYING` | `ARTIFACT_REVISED` | 仅 `VERIFYING`；新 Artifact 校验通过且与 Spec/轮次一致；父任务子任务规则满足；同 ID 同字节幂等 | `GATE_CHECKING` | 写修订 Artifact；`active_artifact_*` 指向新 artifact；`active_attempt_id=att-<task>-r<NNN>-regate<k>`；保留 `last_verdict_*`；清空终态字段；`failed_rounds` 不变；payload 含 `previous_artifact_id`、`artifact_id`、`attempt_id`、`round`、`reason` |
| `GATE_CHECKING` | `GATE_PASS` | Gate Verdict 通过校验与聚合检查；`attempt_id`/`artifact_id`/`round` 匹配；`exit_code=0` | `VERIFYING` | 写 Verdict；`last_verdict_*`；**不重置** `failed_rounds`；进入 `VERIFYING` |
| `GATE_CHECKING` | `GATE_FAIL` | Gate Verdict 通过；匹配；`exit_code=1` | `IN_PROGRESS` 或 `BLOCKED_FOR_HUMAN` | 写 Verdict；`last_verdict_*`；`failed_rounds += 1`；`decide()` 为 BLOCK → `BLOCKED_FOR_HUMAN`（`blocked_reason` 含 rounds/max/reason/verdict_id）；否则 `IN_PROGRESS` 且 `round += 1`、清 `active_artifact_*`、保留 `last_verdict` 指向失败 Verdict |
| `GATE_CHECKING` | `GATE_UNDECIDABLE` | Gate Verdict 通过；匹配；`exit_code=2` | `BLOCKED_FOR_HUMAN` | 写 Verdict；`last_verdict_*`；`blocked_reason=verdict.reason`；`failed_rounds` 不增加 |
| `VERIFYING` | `VERIFY_PASS` | Verify Verdict 通过；匹配；`exit_code=0` | `DONE` | 写 Verdict；`last_verdict_*`；`failed_rounds=0`；进入终态 |
| `VERIFYING` | `VERIFY_FAIL` | Verify Verdict 通过；匹配；`exit_code=1` | `IN_PROGRESS` 或 `BLOCKED_FOR_HUMAN` | 写 Verdict；`last_verdict_*`；`failed_rounds += 1`；`decide()` 为 BLOCK → 终态（`blocked_reason`）；否则 `IN_PROGRESS` 且 `round += 1`、清 `active_artifact_*`、保留 `last_verdict` 指向失败 Verdict |
| `VERIFYING` | `VERIFY_UNDECIDABLE` | Verify Verdict 通过；匹配；`exit_code=2` | `BLOCKED_FOR_HUMAN` | 写 Verdict；`last_verdict_*`；`blocked_reason=verdict.reason` |
| 任意非终态 | `ESCALATE` | 必须带非空 `reason`（≤4000） | `BLOCKED_FOR_HUMAN` | `blocked_reason=reason`；进入终态（保留已有 artifact/verdict 指针作审计；不改变 `last_verdict`） |
| 任意非终态父任务 | `CHILD_BLOCKED` | 任一子任务状态为 `BLOCKED_FOR_HUMAN`（按声明顺序取第一个） | `BLOCKED_FOR_HUMAN` | `blocked_reason="child <id> blocked: <child reason>"`；进入终态；幂等（已终态则不动） |
| 任意终态 | `NOTIFY_ACK` | `event_id` 等于 `notification.event_id`；仅 `mark_notified` 触发 | 同状态 | 管理事件；`notification.pending=false`；`seq += 1`；重复同 event_id 返回当前 state（幂等） |

明确禁止：

- 任何未列出的 `(状态, 事件)` 组合一律抛 `InvalidTransition`，不写任何文件。
- 不改变状态的管理事件只有 `SPEC_UPDATED`（仅 `SPEC_READY`）与 `NOTIFY_ACK`（仅终态且匹配 `notification.event_id`）。
- `DONE` / `BLOCKED_FOR_HUMAN` 是终态；MVP 没有自动迁出，也没有“人类点击后恢复”的状态。人工处理完成视为新任务。
- 不允许从 `SPEC_READY` 直接跳 `GATE_CHECKING`/`VERIFYING`/`DONE`；`IN_PROGRESS` 不能直接 `DONE`；`GATE_CHECKING` 不能直接 `DONE`。
- `GATE_FAIL`/`VERIFY_FAIL` 只在“当前轮次结束为失败”时计数一次；同一轮不可能同时产生 Gate 和 Verify 两个失败（Gate 失败即结束本轮，Gate 通过后才进入 Verify）。

### 4.3 轮次（round）与熔断

- `round` 是执行尝试序号：首次 `DISPATCH` 为 1；每次从 `GATE_CHECKING`/`VERIFYING` 打回重试进入 `IN_PROGRESS` 时 `round += 1`。
- 执行 subagent 的 Artifact 必须写当前 `state.round`；写错轮次直接拒绝。
- 只有 `VERIFY_PASS` 到 `DONE` 才把 `failed_rounds` 归零；`GATE_FAIL` 与 `VERIFY_FAIL` 都计入同一连续失败计数；`*_UNDECIDABLE` 直接 `BLOCKED_FOR_HUMAN`，不计入重试次数。
- 示例：
  - 第 1 轮 Gate 1 → `failed_rounds=1` → 重试（若 max=2）；第 2 轮 Gate 1 → `failed_rounds=2` → `BLOCKED_FOR_HUMAN`。
  - 第 1 轮 Gate 0、Verify 1 → `failed_rounds=1` → 重试；第 2 轮 Gate 0、Verify 0 → `DONE`（`failed_rounds=0`）。
  - 第 1 轮 Gate 2 → `UNDECIDABLE` → 直接 `BLOCKED_FOR_HUMAN`。

### 4.4 单层父/子任务规则

父/子关系是 **单层、不可变** 的（对应 Spec 1.1.0 的 `parent_task_id` 与 `child_task_ids`，二者互斥）：

1. **父任务先创建**：可带 `child_task_ids`（1..32 个唯一 id）。在 `_create.lock` 下检查：`task_id` 不在任何已有父任务的 `child_task_ids` 预留中；`task_id` 不等于任一子 id；每个子 id 尚不存在对应任务目录；每个子 id 未被其它父任务预留。预留通过“父任务 spec/state 中的 `child_task_ids`”表达，无需单独预留文件。
2. **子任务后创建**：带 `parent_task_id`。在 `_create.lock` 下检查：父任务存在且非终态；父任务没有自己的 `parent_task_id`（禁止嵌套）；父任务 spec 与 state 的 `child_task_ids` 都包含该子 id；子任务自身不含 `child_task_ids`；`task_id` 不等于父 id；该 id 未被其它父任务预留；`task_id` 尚不存在。创建时持有父任务锁后写子任务。
3. **顶层创建**（无 `parent_task_id`）若 `task_id` 已被任一已有父任务预留为其子，则拒绝；避免未关联任务抢占预留 id。
4. **不可变**：`parent_task_id`、`child_task_ids` 属于 `update_spec` 不可变字段。
5. **父任务 `DISPATCH`**：若声明了子任务，要求所有子任务目录存在且其 `parent_task_id` 互为指向；否则 `ValidationError`。
6. **父任务 `SUBMIT_ARTIFACT`**：要求所有声明子任务状态为 `DONE`；任一子任务 `BLOCKED_FOR_HUMAN` 或未完成则拒绝（阻塞传播由 `CHILD_BLOCKED` 处理）。
7. **子任务终态传播**：子任务在 `record_verdict`/`escalate` 进入终态并**释放子任务锁后**调用 `reconcile_parent`；父任务在 `get_task`/`reconcile_parent`/各写操作加载后检查子任务状态，若任一子任务 `BLOCKED_FOR_HUMAN` 且父任务非终态，则父任务走 `CHILD_BLOCKED` 进入 `BLOCKED_FOR_HUMAN`，`blocked_reason="child <id> blocked: <reason>"`，并触发父任务终态通知。幂等：父任务已终态则不再变化。
8. **多仓库边界**：跨仓库协作 = 多个独立顶层任务；**MVP fan-in 只支持单仓库共享 `repo_root` 与 `base_commit`** 的父/子任务（见 §6.3）。若子任务仓库/基线不一致，fan-in 以 `ESCALATE` 阻断父任务。

### 4.5 锁顺序（防死锁）

- 跨任务规则：**绝不持有子任务锁等待父任务**。
- 父任务操作：先锁父任务，再按 `task_id` 字典序锁其已存在的子任务。
- 子任务终态提交：提交并释放子任务锁后，再调用 `reconcile_parent`（内部获取父+子排序锁）。
- `create_task`：先锁 `_create.lock`，再按需锁父/目标任务锁（父创建子时：`_create` → 父 → 子）。
- 普通单任务操作：仅锁该任务。
- 锁等待默认 30 秒，超时 `LockTimeout`；进程崩溃时 OS 自动释放锁。

---

## 5. Spec 的“活”与冻结

- Spec 的 JSON 文件是任务的唯一规范来源。允许在 `SPEC_READY` 阶段通过 `update_spec(task_id, spec)` 更新：`title`、`objective`、`frozen_boundaries`、`acceptance_commands`、`verification`、`max_failed_rounds`。
- **不可变字段**（`update_spec` 修改即 `ValidationError`）：`schema_version`、`task_id`、`workspace`、`created_at`、`parent_task_id`、`child_task_ids`。
- `update_spec` 在同一任务锁内：校验完整 Spec（并填充默认值）→ 规范化序列化 → 在 `history.jsonl` 追写 `SPEC_UPDATED` 事件（`payload` 含完整新 Spec 与 `spec_sha256`，`state` 快照里的 `max_failed_rounds` 同步更新）→ 原子写 `spec.json` 与 `state.json`。
- 加载时若 `spec.json` 缺失或字节哈希不等于最后一条 `CREATE`/`SPEC_UPDATED` 记录的 `spec_sha256`，自动从 history 的最后 Spec 快照原子恢复；若 history 中没有合法快照则 `IntegrityError`（fail closed）。
- 首次 `DISPATCH` 时记录 `spec_sha256`；此后任何 `update_spec` 被拒绝，`submit_artifact`/`record_verdict` 都先验证当前 `spec.json` 哈希等于 `state.spec_sha256`；不相等 → `IntegrityError`（不自动改状态）。
- 修改已派发任务的 Spec：新建任务，或人类显式处理旧任务；MVP 不提供自动改 Spec 的迁移。

---

## 6. 门禁与独立复验

### 6.1 `gate_runner`（机械门禁，确定性本地执行）

`GateRunner(board, now=None).run(task_id) -> state`，要求任务处于 `GATE_CHECKING`。固定 Git 参数与步骤，任一步非 0 即停止并产出 Gate Verdict：

1. **基线完整性（synthetic `baseline-integrity`）**：
   - `repo_root` 存在且是 Git 仓库；`base_commit`、`commit_sha` 对象可读（不满足 → 基础设施错误 `exit_code=2` UNDECIDABLE）；
   - `commit_sha != base_commit`；`base_commit` 是 `commit_sha` 祖先（`git merge-base --is-ancestor`）；Artifact `branch` 的 ref（不以前缀 `refs/` 开头则加 `refs/heads/`）可解析且包含 `commit_sha`；不满足 → 产物句柄错误 `exit_code=1` BLOCK；
   - 实际 diff 固定用 `git -C repo -c core.quotepath=false diff --name-status -z --find-renames base_commit commit_sha` 解析（`status\0path\0`，`R***\0old\0new\0`），得到的 `(path, change_type, old_path)` 元组排序后必须与 Artifact `changed_files` 完全一致；重复路径拒绝；不一致 → synthetic `baseline-integrity` `exit_code=1`；
   - 无法读取仓库对象/执行 git 失败/物化失败等基础设施错误 → synthetic `exit_code=2`。
2. **干净工作树**：`git archive --format=tar commit_sha` 解包到临时目录；默认无 `.git`（选项 B）。若 Spec 显式设置 `gate_git_metadata: true`，则只在该快照树中初始化一个全新的单提交合成 `.git`（选项 A）：仅含当前快照树（强制纳入快照树中即使被 `.gitignore` 匹配的文件），无宿主历史、无 remote、无 hooks、无黑板路径，且绝不挂载/复制宿主真实 `.git`；失败 → `baseline-integrity` `exit_code=2`；结束在 `finally` 中清理。
3. **冻结边界（synthetic `frozen-boundaries`）**：对实际 diff 的每个路径（rename 同时检查 `old_path` 与 `path`；added/modified/deleted 检查对应路径）与 `Spec.frozen_boundaries.paths` 匹配；命中 → 唯一 synthetic check `frozen-boundaries` `exit_code=1`，`reason` 列出命中路径（有界），不执行验收命令。
   - **Glob 语义**：模式与路径均为规范化 POSIX 相对路径，大小写敏感；按 `/` 分段匹配，`**` 匹配零或多个段，段内 `*` 匹配任意非 `/` 字符，`?` 匹配单个非 `/` 字符，`[...]` 字符类（`fnmatchcase` 语义）；模式不得含绝对路径/盘符/`..`/反斜杠/未闭合字符类；要冻结整个目录写作 `dir/**`。非法模式 → `ValidationError`。
4. **验收命令**：按 `Spec.acceptance_commands` 顺序，在干净工作树内以 Linux `/bin/sh -c <command>` 执行，cwd = `worktree/<cwd>`（解析后必须在工作树内，否则该 check `exit_code=2` UNDECIDABLE）；受控环境仅含 `PATH`、`LANG=C.UTF-8`、隔离临时 `HOME`、`AGENT_BLACKBOARD_TASK_ID`、`AGENT_BLACKBOARD_ROUND`、`AGENT_BLACKBOARD_ATTEMPT_ID`；超时按 `timeout_seconds`，用 `start_new_session=True` 启动并在超时时 `killpg(SIGKILL)`。
   - stdout/stderr 追加写入 `<task_dir>/logs/round-NNN/<attempt_id>/<check_id>.log`（不覆盖，append）；Verdict check 记录相对任务目录的 `log.path` 与写入后完整日志文件的当前 `sha256`；
   - 退出码归一化：`0/1/2` 原样保留；其它非零、被信号杀死或超时 → `1` BLOCK（实际进程退出码在 0..255 时记录 `raw_exit_code`，超时在 `reason` 标注）；启动失败/工作树物化等基础设施异常 → `2` UNDECIDABLE；
   - 每个已执行命令写入 `checks[]`（顺序）：`id`、`exit_code`、可选 `raw_exit_code`/`duration_ms`/`reason`/`log`；第一个非 0 即停止，顶层 `exit_code`/`result` 取该值；全部通过则 `exit_code=0`、`reason="all N acceptance commands passed"`。
5. **Verdict**：`schema_version="1.0.0"`、`stage="gate"`、`produced_by="gate_runner"`、`task_id`/`artifact_id`/`attempt_id`/`round` 与当前一致、`verdict_id`（如 `v-gate-<sha256(task_id|attempt_id|now|exit)[:20]>`，≤64）、`created_at=now`；经 `board.record_verdict` 落盘并迁移。门禁自身无 LLM、无网络决策。

### 6.2 独立复验（`VERIFYING`）

- 只有 Gate `exit_code=0` 后才进入 `VERIFYING`。
- `dispatcher` 通过 `adapter.spawn_subagent("verifier", ...)` 拉起隔离上下文复验：
  - 临时沙箱目录由协调器构造：`git archive --format=tar commit_sha` 解包到沙箱根（**无 `.git`**）；写只读（0o444）规范化 `spec.json`；写 `diff.patch`（`git -C repo -c core.quotepath=false diff --no-color base_commit commit_sha` 的原始字节）；不写入任何黑板文件、`history.jsonl`、gate 日志或 `artifact.summary`（`dispatcher` 只传 handle，CLI adapter 对 verifier 的 stdin payload 也剥离 `artifact.summary`）。
  - adapter 以全新 session 启动 verifier（`producer_session_id` 必填，`produced_by="independent_subagent"`），执行黑盒检查并返回 `stage="verify"` 的 Verdict（`checks` 非空，如 `id="independent-verify"`）；协调器校验/补齐 envelope（`stage`、`produced_by`、`task_id`、`artifact_id`、`attempt_id`、`round`），写入黑板走同一 `record_verdict`。沙箱结束后在 `finally` 清理。
  - 复验 subagent 失败/超时由协调器 `escalate` 或返回 `exit_code=2`；`record_verdict` 的 0/1/2 语义与 Gate 相同。
- 隔离信任边界声明见 §1.8：沙箱与上下文隔离是 MVP 的文件系统布局信任模型，不声称 OS 级强制。

### 6.3 父任务 fan-in 聚合（单仓库）

`Dispatcher.run(parent_id)`：

- 若父任务 `SPEC_READY`，先 `dispatch`（校验所有声明子任务存在且互链）。
- 对每个子任务：`DONE` 跳过；`BLOCKED_FOR_HUMAN` 确保父任务已 `reconcile`/阻断；其余通过 `ThreadPoolExecutor` **并行**驱动（单层并发的每个子任务独立锁、独立任务目录与 branch）。子任务在各自终态投递自己的通知。
- 全部子任务结束后重新加载父/子：若任一子任务 `BLOCKED_FOR_HUMAN` 或父任务已阻断 → 投递父任务通知并返回父任务；若所有子任务 `DONE` → 驱动父任务。
- 父任务 `IN_PROGRESS` 时执行 **core git fan-in merge**：
  - 要求父、所有子任务 spec 与 child artifact 的 `repo_root`（`os.path.abspath` 比较）与 `base_commit` 一致；否则 `board.escalate(parent_id, "fan-in ... differs")`；
  - 确定性分支 `blackboard-fanin-<hash>`、确定性 worktree 临时路径（`hash` 来自 `parent_id` 与 `round`，长度受控 ≤64）；先做陈旧恢复：`git worktree remove --force <path>`（忽略错误）、`git worktree prune`、`git branch -D <branch>`（忽略错误），再从父 `base_commit` 重建：`git worktree add --detach <path> <base_commit>` + `git checkout -B <branch>`；
  - 按父 Spec `child_task_ids` 顺序对每个子任务最终 artifact 的 `commit_sha` 执行 `git -c user.name=agent-blackboard -c user.email=agent-blackboard@example.invalid -c commit.gpgsign=false merge --no-ff --no-edit <sha>`；冲突/失败 → `git merge --abort`、移除 worktree/prune、`board.escalate(parent_id, "fan-in merge conflict: ...")` 并清理；
  - 否则取 `HEAD` 为 `commit_sha`（允许 changed_files 为空但仍为有效 merge commit），用同一固定 name-status 解析器从 `base_commit..HEAD` 生成 `changed_files`；移除临时 worktree/prune，**分支 ref 保留在 repo_root**；
  - 构造聚合 Artifact：`artifact_id` 确定性 `fanin-<hash>`（≤64）、`task_id=parent_id`、`round=state.round`、`producer="fanin-merger"`、workspace 为父 repo/base/branch/HEAD、`changed_files` 为实际 diff、`summary="fan-in aggregate of N child tasks"`、`artifacts=[]`、`created_at=board.now()`；经 `board.submit_artifact` 提交（父 fan-in guard 要求所有子任务 DONE），随后同一循环执行父 Gate/Verify。
- 多仓库不支持单个父任务的 fan-in：跨仓库工作拆为独立顶层任务。

---

## 7. `board.py` 公开接口、事务与恢复

### 7.1 接口

```python
class Board:
    def __init__(self, root=None, *, project=None, clock=None, id_source=None, lock_timeout=30.0): ...
    def create_task(self, spec: dict, *, now=None) -> dict: ...
    def get_task(self, task_id: str) -> dict: ...
    def get_spec(self, task_id: str) -> dict: ...
    def task_dir(self, task_id: str) -> Path: ...
    def list_tasks(self, state: str | None = None) -> list[dict]: ...
    def update_spec(self, task_id: str, spec: dict, *, now=None) -> dict: ...
    def dispatch(self, task_id: str, *, now=None) -> dict: ...
    def submit_artifact(self, task_id: str, artifact: dict, *, now=None) -> dict: ...
    def record_verdict(self, task_id: str, verdict: dict, *, now=None) -> dict: ...
    def escalate(self, task_id: str, reason: str, *, now=None) -> dict: ...
    def reconcile_parent(self, task_id: str, *, now=None) -> dict: ...
    def mark_notified(self, task_id: str, event_id: str, *, now=None) -> dict: ...
    def get_history(self, task_id: str) -> list[dict]: ...
    def get_artifact(self, task_id: str, artifact_id: str) -> dict: ...
    def get_verdict(self, task_id: str, verdict_id: str) -> dict: ...
    def now(self) -> str: ...
```

- `create_task` 接收待建 Spec；若调用方未给 `task_id`/`created_at`，板子先填充后再按 Spec schema 校验；支持测试注入 clock/id_source。
- 方法返回深拷贝的完整 `state` dict（不含秘密）；`get_spec`/`get_history`/`get_artifact`/`get_verdict` 返回深拷贝对象。

### 7.2 事务、历史权威与哈希链

- 所有会写盘的方法在锁内执行；加载/恢复同样在锁内完成。
- **`history.jsonl` 是唯一权威**，`state.json` 是物化视图：
  - 每条 history 行包含 `seq`、`event`、`from_state`、`to_state`、`round`、`failed_rounds`、`at`、`payload`、`state`、`prev_hash`（上一条 `entry_hash`，首条为 64 个 `0`）、`entry_hash`（对该行除 `entry_hash` 外规范化 JSON 的 SHA-256）；
  - 写事务顺序：在锁内计算新 state → 按规范化 JSON 追加一行 history 并 `fsync` → （按需，如 `update_spec` 写 `spec.json`）→ 原子写 `state.json`（临时文件 + `fsync` + `os.replace` + 目录 fsync）→ 释放锁；
  - 加载：校验哈希链、`seq` 连续、事件合法性、`from_state`/`to_state` 与 state 快照一致；`state.json` 仅在 `seq` 与 `history_head_hash` 都等于 history 最后一行且 `state` 完全相等时采用，否则从最后 history 快照原子重建；若 `state.json` 的 `seq` 大于 history 最后 seq（领先）→ `IntegrityError`；
  - **撕裂尾行恢复**：仅允许最后一行无换行或 JSON 解析失败（崩溃造成不完整）时，在任务锁内截断该尾行并 `fsync`，再用剩余 history 重建 `state.json`；中间行损坏、哈希链断裂、有效 JSON 但哈希不匹配 → `IntegrityError`（fail closed）。
- **写盘前校验 once more**：`spec.json` 哈希、当前 `active_artifact`/`last_verdict` 文件哈希与 state 记录一致；不一致 `IntegrityError`（spec 缺失/不匹配优先按 §5 从 history 快照恢复，无快照则 `IntegrityError`）。

### 7.3 幂等重放与崩溃恢复

- **重放**：`dispatch` 对已经 `IN_PROGRESS` 的重复调用返回当前 state（不新增 history）；`submit_artifact` / `record_verdict` 若同 ID 文件已存在且规范化字节完全一致，返回当前 state（幂等，不重复写）；同 ID 不同字节 → `IntegrityError`。若文件已写但 history 尚未提交（崩溃在文件写入与 history 追加之间），重放同字节会继续完成迁移。
- **崩溃恢复（由 dispatcher 执行，board 不自动改状态）**：
  - `GATE_CHECKING`：保留 `active_artifact_id` 与 `active_attempt_id`；重启后 dispatcher 可对同一 artifact/attempt 重跑门禁（同一 `attempt_id`，日志按 attempt 追加），或 `escalate`；
  - `VERIFYING`：保留 `active_artifact_id` 与 `active_attempt_id`；重启后 dispatcher 可重新拉起全新隔离复验（新 `producer_session_id`；`attempt_id` 仍绑定当前状态），或 `escalate`；
  - `IN_PROGRESS`：保留 `round` 与 `active_attempt_id`、以及上一次失败的 `last_verdict`；重启后可让执行 subagent 继续/重做同一轮（Artifact 每轮只接受第一个合法提交），无法恢复则 `escalate`；
  - 所有恢复动作最终都落到同一 6 状态机与同一校验。

### 7.4 并发、并行与隔离

- 锁粒度是 `task_id`（父任务额外按 §4.5 锁子任务排序）；一个任务同一时刻只有一个写事务；不同任务可并行。
- 并行子任务由 dispatcher 以多个 `task_id` 并行驱动（每个子任务有自己的 Spec/目录/锁/branch），父任务在全部子任务完成后做 fan-in merge 与聚合验收（§6.3）。
- 两个 subagent 各自使用独立隔离工作目录/上下文；完成即销毁；产物通过 Artifact 句柄登记回黑板。

---

## 8. 人类通知边界（MVP）

- `board.py` 不发通知、不 import 任何适配器；终态只在 state 写 `notification`（§4.1）及幂等键 `event_id`（`<task_id>:<seq>`）。
- **简报由 core 的纯函数 `format_brief(state, task_id, reason=None)` 生成**：空白归一化为单空格，输出中性文本（包含状态、任务 ID、阻断原因/决策点）；长度上限 **≤150 个 Unicode code point**（Python `len()`），超长截断为前 147 个 code point + `…`（总长 148）；adapter 只负责投递、不改写业务语义。
- `dispatcher.py` 看到终态且 `notification.pending` 时调用 `adapter.notify_human(event_id, task_id, state, brief)`；发送成功后调用 `board.mark_notified(task_id, event_id)` 清除 pending 并追加 `NOTIFY_ACK`；`DONE`/`BLOCKED_FOR_HUMAN` 各只通知一次（至多一次语义）。
- 中间状态（`SPEC_READY`/`IN_PROGRESS`/`GATE_CHECKING`/`VERIFYING`）、每次打回、每次复验均不通知人类。
- 通知失败不回滚状态；`dispatcher` 捕获异常（含 `DeliveryUncertain`），记录到 stderr，保持 `notification.pending=true` 并返回当前 state；下次运行用同一 `event_id` 重试。重启后 `notification.pending=true` 可安全重试。
- **`adapters/codync_outreach_adapter.py` 至多一次账本**：自有账本默认 `~/.agent-blackboard/outbox/outreach-ledger.jsonl`，POSIX `fcntl` 文件锁下原子执行“查账本 + 追加 `{"event_id":..., "at":...}` + `fsync`”，**先记账后调用传输**；同 `event_id` 已记账则跳过传输并返回成功。传输抛错/超时抛 `DeliveryUncertain`（账本已记录，存在已知丢失窗口：干净失败时也不会重发），dispatcher 保持 pending，下次重试跳过传输并清除 pending。适配器与 `codync-outreach` 零源码共享、不写其状态。
- 适配器接口预留 `ask_decision`（MVP 自动流程不调用），未配置命令时 `NotImplementedError`。

---

## 9. MVP 决策与边界（v3 已拍板）

1. `UNDECIDABLE (exit 2)` → 直接 `BLOCKED_FOR_HUMAN`，不消耗自动重试/`failed_rounds`。
2. 复验失败（exit 1）计入同一 `failed_rounds` 熔断；Verify 0 才 `DONE`。
3. Spec 仅 `SPEC_READY` 阶段可改部分字段；首次 `DISPATCH` 后按 `spec_sha256` 钉死。
4. 门禁命令使用 Linux `/bin/sh -c` 字符串 + 退出码归一化；受控环境与进程组超时。
5. 并行子任务使用单层 `parent_task_id`/`child_task_ids` + dispatcher 并行 + core fan-in merge；不支持多级嵌套与多仓库单父 fan-in。
6. 通知仅在两个终态各至多一次；简报由 core 生成 ≤150 code point；`ask_decision` 预留。
7. 默认 `board_root = ~/.agent-blackboard/boards/<project>/`；显式 `root` 可用；拒绝把黑板放进任务仓库。
8. 复验隔离采用 `git archive` 沙箱 + 只读 Spec + diff，无 `.git`/黑板文件；信任边界声明见 §1.8。

---

## 10. 与实现/验收的对应

实现模块：`core/errors.py`、`core/validation.py`、`core/brief.py`、`core/circuit_breaker.py`、`core/board.py`、`core/gate_runner.py`、`core/dispatcher.py`、`adapters/base.py`、`adapters/cli_adapter.py`、`adapters/codync_outreach_adapter.py`。

离线验收路径（`tests/test_blackboard.py`）：

1. 一次 Gate 0 → Verify 0 → `DONE`，仅 1 次终态通知；
2. Gate 1（重试轮次 +1，`last_verdict` 指向失败 verdict、`active_artifact` 清空）→ Gate 0 → Verify 0 → `DONE`；
3. 连续 2 轮失败 → `BLOCKED_FOR_HUMAN`，仅 1 次终态通知；
4. 两个无冲突子任务同仓库并行执行（断言重叠）→ fan-in merge → 父 Gate 0 → Verify 0 → `DONE`；子任务阻断 → 父任务 `CHILD_BLOCKED` → `BLOCKED_FOR_HUMAN`。

额外确定性检查：非法迁移、Spec 更新与不可变字段、Spec 哈希篡改恢复、Artifact/Verdict 篡改、重复 ID 幂等与字节冲突、历史哈希链/撕裂尾恢复/中间损坏/state 领先、路径与 glob 逃逸拒绝、父子预留/缺失/未完成 guard、基线 diff 不一致、冻结边界 rename 双侧、退出码归一化、超时、Verdict 聚合一致性（含 log 路径逃逸）、Verify 重复 check、150 code point 简报、通知 pending 跨重启与失败重试、outreach 账本并发至多一次、默认 board_root 隔离、CLIAdapter payload、jsonschema 校验落盘文件。

---

## 11. 广义协作层（v0.4.0）

协作层为 opt-in：任务目录没有 `collab/marker.json` 与 `control.json` 时保持 v3 行为（既有 `dispatch`/`submit_artifact`/`record_verdict`/`escalate`/`mark_notified` 的 `actor_id` 可省略）。一旦存在 marker，控制面与黑板写操作必须 fail closed 校验。

### 11.1 Team profile 与治理

- 默认路径 `~/.codync/diy/team_profile.json`；`load_team_profile(path=None, *, required=True)` 缺失时 required 抛 `ValidationError`，否则返回 `None`；无效 JSON/结构、JSON 重复键一律 `ValidationError`。
- **唯一共享 Schema**：磁盘上的 profile 只有一份，契约位于仓库根 `schemas/team-profile.schema.json`（`schema: "bpc.manage/v1"`），由 `bpc.manage`、`blackboard` 与根入口 `codync-diy sync/check` 共同消费；禁止同仓维护同名不同构的第二套 profile Schema。示例见 `schemas/examples/team_profile.example.json` 与 `schemas/examples/team_profile.legacy.example.json`。
- 磁盘结构（共享 `bpc.manage/v1`）：必需 `schema`、`company`；可选 `organization`、`companies[]`（id 唯一且必须包含活动 company 的 id+name）、`members`（键为 slug；每项 `governance_role ∈ {admin, lead, member}`、可选 `capabilities` 如 `worker:code`/`lens:verdict_only`/`lens:direct_patch`、`company` 等）或旧形状 `admin`/`lead`/`workers`/`lenses`、`outreach`，以及 `blackboard` 块（共享 Schema 与 `bpc.manage` 对仅编译/outreach 的 profile 允许省略该块，`blackboard` 运行时要求其存在且外部加载禁止用 `runtime_schema` 跳过校验；`primary_group` 非空、`quiet_when_human_away` 布尔、`terminal_brief_max_chars` 1..150、`lenses` 映射 1..32、`transport` 两个开关必须为 `false`）。`blackboard.lenses` 每项含 `bot`、`scope_globs` 非空、`allowed_patch_globs`（`VERDICT_ONLY` 必须为空、`DIRECT_PATCH` 必须非空且每项必须属于低风险 allowlist `README.md`/`docs/**`）、可选 `mode` 与 `rubric_path`；`mode` 必须与 bot 的 `lens:*` capability 一致。未知字段一律拒绝。标识符不得含路径分隔符、空白或控制字符，且不得为 `.`/`..`；glob/repo path 拒绝绝对路径、盘符、反斜杠、空段、`.`/`..` 段。
- 运行时校验（`validate_team_profile`）将共享 profile 规范化为内部 runtime 视图（`runtime_schema="codync.blackboard/team-profile-runtime/v1"`，字段 `governance`/`workers`/`lenses`/`transport`），该 runtime 视图不是第二套磁盘 Schema，仅供内部消费者使用；`validate_team_profile` 对已规范化的 runtime 视图幂等。解析身份时恰好一个 admin、至多一个 lead 且 lead != admin、至少一个 worker、lens bot 必须解析到已知成员且 capability 与 mode 匹配。**角色/成员标识符全局唯一**（admin、lead、worker id、lens id 不得复用），但允许同一个物理 bot 同时持有不同角色（如 worker + lens，`lens.bot` 可指向 worker 成员；不得静态禁止 `lens.bot == worker.id`）。
- `default_commander(profile)` = lead（存在时）否则 admin。`role_of(profile, id)` 返回 `admin`/`lead`/`None`；`validate_identity(profile, id)` 接受所有配置的 admin/lead/worker/lens bot，其他身份抛 `AuthorizationError`。
- `authorize_action(profile, actor_id, action, control=None)`（commander-first）：
  - **传入 `control` 时**：除 admin 的紧急控制面动作 `force_cancel` / `emergency_supersede` 外，所有任务级 `LEAD_ACTIONS`（`create_spec`、`dispatch_workers`、`schedule_lenses`、`aggregate`、`rework`、`terminal_brief`）统一硬校验 `isinstance(control, dict) and control["commander_id"] == actor_id`；不满足一律 `AuthorizationError`。因此 handoff 后旧 lead 不得再执行任何任务级动作，未 handoff 时 admin 也不得越过当前 lead 执行 `terminal_brief`。仅 admin 可执行的 `ADMIN_ACTIONS`（含 `env_ops`、`team_ops`、`cancel`、`supersede`、`force_cancel`、`emergency_supersede`、`audit`、`final_closeout`、`judge`、`fallback_dispatch`）不受 commander 校验；lead 执行任何 admin 动作（含紧急动作）均拒绝。
  - **未传 `control` 时**：lead 可执行全部 `LEAD_ACTIONS`；admin 仅在 profile 不存在 lead（fallback commander）时可执行 lead 动作，lead 在场时拒绝。
  - 非 admin/lead 或未知动作拒绝（未知动作 `ValidationError`）。
- 自审防护（Q4）：`validate_review_bundle` 拒绝条目 `session_id == bundle.producer_session_id`；`LensRunner` 在运行期（包括复用已落盘输出时）若 lens 输出的 `session_id == producer_session_id` 或 `lens.bot == artifact.producer`，转为合成 `exit_code=2`、`rule_id="lens-self-review"` 的 UNDECIDABLE 输出；持久化/阶段复用 bundle 校验拒绝自审 lens bot 的非 exit2 结果；合成错误 session 不得与 `producer_session_id` 冲突。

### 11.2 Task control、handoff、supersede 与取消 fence

- `TaskControlStore(board, clock=None)` 初始化顺序：先原子写 `collab/marker.json`，再写 `control.json` 并追加首条 `INITIALIZED` 控制历史。控制历史 `control-history.jsonl` 每条含 `seq/event/at/payload/prev_hash/entry_hash`，`entry_hash` 为除自身外规范化 JSON 的 SHA-256，逐条 `fsync`。所有控制更新先原子持久化 `control.json`，再追加控制历史；显式控制读取/对账与写操作（`TaskControlStore.get/reconcile/sync_from_board` 及控制变更、`load_control_optional(..., reconcile=True)`）若 control 领先 history 一条则补写 `RECOVERED`，若 history 领先 control 一条则推进 control 序列（fence 另行对账、终止已登记进程），不使可恢复任务卡死。`load_control_optional` 默认是纯读取：不写任何控制/历史文件、不终止进程、不修复；**受控任务**的黑板只读方法（`get_task/get_spec/get_history/get_artifact/get_verdict/list_tasks`）必须保持无副作用；**legacy 无 control 的父任务**保留原兼容行为（不修改 legacy 代码，仅在文档收紧受控任务契约）。`collab/marker.json` 与 `control.json` 二者缺一、`control-history.jsonl` 无 marker/control 孤儿链、或 `task_id` 不等于任务目录名，均 `IntegrityError` fail closed。
- `control.json` 字段：`schema_version="1.0.0"`、`task_id`、`commander_id`、`status ∈ {ACTIVE, CANCELLED, DONE, BLOCKED_FOR_HUMAN}`、`boss_active`、`superseded_by`、`supersedes`、`failed_rounds`、`max_failed_rounds`、`active_processes`、`handoffs`、`read_only_bots`、`terminal_commander_id`、`terminal_event_id`、`terminal_notified`、`history_seq`、`board_state`、`created_at`、`updated_at`。
- 黑板写操作（`update_spec`/`dispatch`/`submit_artifact`/`record_verdict`/`escalate`/`reconcile_parent`/`mark_notified`/`revise_artifact`）在任务锁内执行 `_require_control_authorization_locked`：
  - marker/control 任一缺失、字节损坏、task_id 不一致、控制状态与黑板明显冲突 → `IntegrityError`（fail closed）。
  - `ACTIVE` 时 actor 必须等于当前 `commander_id`；终态后 `mark_notified` 要求 actor 等于 `terminal_commander_id`（缺失时回落当前 commander）；legacy 任务不变。
  - marker 先于 control 写入，所以崩溃在两者之间时 marker 存在而 control 缺失 → fail closed。
- `_commit_locked` 将 `failed_rounds`/`max_failed_rounds`/`board_state` 与终态字段（`status`、`terminal_commander_id`、`terminal_event_id`、`terminal_notified`）镜像到 control；history/state/control 任一步失败会回滚全部任务文件，避免镜像失败留下半提交状态。`get`/`reconcile`/`sync_from_board` 修复缺失镜像（control ACTIVE 但黑板已终态/失败轮次变化）及取消 fence 对账并追加控制事件；若 control 已终态但黑板非终态 → `IntegrityError`。
- 取消 fence：`cancelled.json` 由 `Board._write_cancel_fence_locked`（或 supersede/cancel）原子写入，包含 `reason`、`superseded_by`、`at`。所有黑板变更、`create_task` 父子路径、`Dispatcher._drive`（以及协作 runner）都检查 fence；命中即拒绝变更（已取消/已替代任务不再派发/创建子任务/通知）。`Board.cancel_fence(task_id)` / `Board.is_task_cancelled(task_id)` 为公开读取接口。公开取消 API `TaskControlStore.cancel_task(task_id, *, profile=None, commander_id=None, reason="cancelled", now=None)`（及模块级 `cancel_task(board, ...)`）按 fence → 终止进程 → control `CANCELLED` → 追加 `CANCELLED` 历史顺序执行；profile 下仅 admin 可取消，重复调用幂等，冲突 fence/已替代任务拒绝。
- `reconcile_parent` 的可选 `actor_id` 在受控父任务上必须为当前已授权 commander，缺失或错误 actor 抛 `AuthorizationError`（不再回落到 commander）；只读 `get_task` 对受控父任务跳过无 actor 的自动对账提交，避免读操作越权改状态。
- `handoff_commander(task_id, from_id, to_id, *, profile, reason=None)`：仅在 `ACTIVE` 下允许；`from_id` 必须当前 commander（否则 `AuthorizationError`）；`to_id` 必须是 profile admin/lead 且不在 `read_only_bots`；成功后 `commander_id=to_id`、`from_id` 加入 `read_only_bots`、追加 handoff 记录与控制历史（先 control 后 history）。相同请求（当前 commander 已是 `to_id` 且最后 handoff 的 from/to/reason 一致）幂等返回；不一致再交接/目标只读/非 ACTIVE 拒绝。
- `supersede_task(old_id, new_id, *, profile=None, commander_id=None)`：
  - 先校验 old control 存在（否则 `IntegrityError`）与权限（profile 时默认 admin；lead 不可执行 `supersede`）。
  - 在共享确定性任务锁内执行：多任务锁按全局父图做 parent-first/lexicographic 拓扑排序（父任务始终先于子任务，无环时取字典序最小拓扑序；同一对任务在任意重叠锁集合中顺序一致），避免并发 supersede 死锁。幂等重复（old 已 CANCELLED 且 `superseded_by == new_id`）仍确保 new 控制面已初始化/链接；冲突 old 状态/不同 new/冲突 `cancelled.json` reason 或 `superseded_by` 拒绝；new 若已存在控制状态必须 ACTIVE 且 `supersedes ∈ {None, old_id}`。
  - 顺序：**先写 old 取消 fence** → 终止 old `active_processes` 中每个进程树 → old control `status=CANCELLED`、`superseded_by=new_id`、追加 `SUPERSEDED` 历史（persist control 后 append history） → 若 new 任务目录存在则创建/更新其 control（`supersedes=old_id`，追加 `INITIALIZED`/`SUPERSEDE_LINK` 历史）；若在 old 更新与 new 初始化之间崩溃，重试会补齐 new 的初始化/链接。
- 进程引用 `{pid, pgid, start_time, token, leader_exited}`：
  - `process_start_time(pid)` 解析 `/proc/<pid>/stat` field 22（正确处理含空格/括号的 comm）；`proc_pids_with_env_token(token)` 匹配环境变量 `AGENT_BLACKBOARD_PROCESS_TOKEN`；`process_group_members(pgid)` 枚举进程组成员。
  - `process_ref_alive` / `terminate_process_tree` 以 `(pid, start_time)` 正身份校验；pid 复用/start_time 不符/self/PID1 永不发信号；仅当 `/proc/<pid>/stat` 的 start_time 与 pgrp 均匹配记录值时才调用 `killpg`，否则仅清理正身份识别的进程/组员；leader 已退出时按 pgid 成员与 token 匹配继续清理子进程。`unregister_process` 在 leader 退出但组内仍存活时保留引用并标记 `leader_exited=true`。

### 11.3 Lens、审阅包与直接补丁

- `lenses.py` 严格校验 Defect（`file` 仓库相对路径、`line>=1`、`rule_id`、`summary`、`repro_cmd`）、LensOutput（`role_id`、`exit_code ∈ {0,1,2}`、`defects`、`patch_diff`、`session_id`；输出含未知字段或 `VERDICT_ONLY` 带非空 patch 拒绝）与 `RoleLens`。
- 路径推导 `derive_patch_paths`：解析 `diff --git` 头、`---/+++`、rename、`git apply --numstat -z`；集合包含 renamed 的 old/new 与 delete 的旧路径；拒绝空/非 diff、二进制（`GIT binary patch`/`Binary files`）、symlink/submodule 模式 120000/160000、`.git`/`.agent-blackboard` 组件、逃逸路径。
- `validate_patch` 对照 lens `allowed_patch_globs` 与 spec `frozen_boundaries.paths` 校验每个推导路径；`apply_patch_sequence` 在确定性 worktree/branch（`collab-patch-<ident>-r<NNN>`）中按顺序 `git apply --check` + `git apply` 后提交一次，固定 commit 身份 `agent-blackboard <agent-blackboard@example.invalid>`；支持 `diff_base_commit` 生成 `changed_files`；失败时删除 worktree、prune 并安全删分支，原仓库工作树不受影响。
- `LensRunner`：`git archive` 一次得到提交快照；按 profile lens 顺序以 `ThreadPoolExecutor(max_workers=min(len(lenses), max_workers))` 并行；每个 lens 独立全新解包沙箱（不含 `.git`/黑板文件/`artifact.summary`），写入只读 `spec.json`、`diff.patch`、`lens.json`（`VERDICT_ONLY` 只读）。输出/补丁原子落盘到 `reviews/round-<NNN>/` 与 `patches/round-<NNN>/`，重启时校验复用已完成输出（不再拉起已完成的 lens，且复用输出仍重新经过自审防护）；确定性写 `reviews/round-<NNN>/bundle.json`（含 `snapshot_sha256`、每 lens 退出码/输出句柄/patch 句柄与校验和、聚合 `defects`）。聚合状态优先级为 exit2 > exit1 > exit0（不按首个非零退出码）；畸形输出或异常转为合成 `exit_code=2`（`lens-invalid-output` / `lens-error`），不可决策。补丁路径解码 UTF-8 失败会转为校验/补丁应用错误；`apply_patch_sequence` 严格校验 branch 名，拒绝选项注入与非法 ref。`LensRunner` 还将所有 `DIRECT_PATCH` lens 的 `allowed_patch_globs` 并集以 `direct_patch_globs` 写入每个 lens payload、沙箱 `lens.json` 与 `state.lens`；`VERDICT_ONLY` prompt 列出该列表并声明这些路径归并行 `DIRECT_PATCH` lens 所有、本身不是 verdict-blocking defect（仅提示性抑制，模型仍可能 BLOCK 或返回空补丁而遗留文档缺陷）。后端仅在所有 lens 通过后应用 direct patch；同轮机械 re-gate 为终态，不会对修订后的最终产物再运行第二轮 `VERDICT_ONLY`。
- 直接补丁合并回主工作树必须由调用方显式执行：`merge_patch_back(repo_root, branch, *, target_branch, commit_sha=None)` 仅接受干净的已检出目标工作树（`git status --porcelain --untracked-files=normal` 必须为空），校验源 tip 与 `commit_sha` 一致、目标分支是源分支祖先（fast-forward only），以 `git merge --ff-only --no-edit` 更新目标分支并复核合并后 HEAD；已合并时幂等返回 `already_merged=true`；任何失败在写入前拒绝，绝不执行隐式 `reset --hard`、`clean` 或丢弃脏工作树。`gc_patch_branches(repo_root, *, target_branch, prefix="collab-patch-", dry_run=False)` 仅删除已合并且未被任何 worktree 检出的补丁分支（`git branch -d`），保留未合并/被检出/删除失败分支。CLI：`core/patch_maintenance.py merge-back --repo --branch --target-branch [--commit-sha]` 与 `gc-branches --repo --target-branch [--prefix] [--dry-run]`。
- `LensRunner` 运行期自审防护：输出 `session_id == producer_session_id` 或 `lens.bot == artifact.producer` 转为合成 `exit_code=2` / `lens-self-review`；`validate_review_bundle` 同时拒绝该 session 碰撞，合成错误 session 主动避开 `producer_session_id`。

### 11.4 `HighSpeedRunner` 与 phase 崩溃恢复

- `HighSpeedRunner(board, adapter, profile=None, *, actor_id=None, boss_active=None, gate_runner=None, control_store=None, lens_runner=None, max_steps=200, clock=None, auto_merge_back=False, merge_back_target=None)`：
  - 未提供 profile 时 `load_team_profile()`；显式 `actor_id` 必须通过 `validate_identity`。
  - `DONE` 结果附带 `final_artifact`（当前 active artifact 的 `artifact_id`、`commit_sha`、`branch`、`repo_root`）。`HighSpeedRunner` 默认**不**自动合并回主工作树，也不 reset/clean 任何工作树；只有调用方显式传入 `auto_merge_back=True` 且 `merge_back_target=<目标分支>` 时，终态 `DONE` 才调用上述显式 `merge_patch_back` 并把结果写入 `merge_back`；`auto_merge_back=True` 缺少目标分支抛 `ValidationError`。
  - 首次运行在控制面不存在时初始化（commander = 显式 actor 或 `default_commander`，admin 在 lead 存在且未 handoff 时不能作 commander）；之后每步读 control，fence/CANCELLED 直接返回当前 state 且**不通知**；actor 必须等于当前 commander（handoff 后旧 actor 抛 `AuthorizationError`）。
  - `SPEC_READY` 授权并 `dispatch`；`IN_PROGRESS` 生成 developer 反馈（上一轮 bundle 的 `defects` 与 `bundle_path`）调用 developer 并 `submit_artifact`；`GATE_CHECKING` 通过 `GateRunner`；`VERIFYING` 走透镜与补丁。
  - 单一 lens pass per developer artifact；lens 全 0 且无直接补丁 → Verify PASS；lens exit1 → Verify exit1（熔断/重试，反馈进入下一轮）；lens exit2 或合成 exit2 → Verify exit2 → `BLOCKED_FOR_HUMAN`（不计 `failed_rounds`）。Verify verdict `checks` 每个 lens 一条（含日志句柄与 sha256），可选合成 `patch-boundary`/`patch-apply` 检查；exit2 时 exit2 检查排在最前以满足聚合一致性；`producer_session_id` 来自 bundle。
  - 直接补丁先对 lens allowed globs 与 spec frozen globs 校验；越界/冻结/应用失败会追加 bundle defect（`patch-boundary-violation`/`patch-apply-error`）并产生 Verify exit1（可重试/熔断），保持 `bundle.json` 与 phase 校验和一致。成功则应用补丁、构造 `producer="collab-lens-patch"`、`artifact_id="art-<ident[:12]>-r<NNN>-patch"` 的修订 Artifact，`Board.revise_artifact` 进入 `GATE_CHECKING`（`attempt_id` 带 `regate<k>`），重新门禁后使用同一 bundle 记录 Verify PASS，**不重跑 lens**。该同轮机械 re-gate 是终态：不会对补丁后的最终产物再运行第二轮 `VERDICT_ONLY`；prompt 抑制仅为提示性策略，模型仍可能 BLOCK，空补丁也可能遗留文档缺陷。
- `validate_review_bundle` 校验 `bundle.task_id == task_dir.name`（提供 `task_dir`/`expected_task_id` 时）与 `bundle.round == expected_round`；`load_review_bundle(..., bundle_path=...)` 可直接加载已校验候选路径。`HighSpeedRunner` 对所有加载的 bundle 校验 task/round、profile lens id 与 mode 精确集合、artifact_id、commit_sha 与 `snapshot_sha256`；`PATCHED_WAITING_REGATE` 修订分支记录 Verify PASS 前额外要求 bundle 状态 PASS、全部 lens exit 0、artifact 为原被审 artifact 且身份/快照匹配。
- Phase 文件 `collab/round-<NNN>/phase.json`（schema_version `1.0.0`，字段 `task_id/round/artifact_id/phase/bundle_path/bundle_sha256/revised_artifact_id/revise_reason/created_at/updated_at`；`phase ∈ {LENS_STARTED, LENS_DONE, PATCHED_WAITING_REGATE, FINALIZED}`）：
  - `LENS_STARTED`：bundle 已存在则校验加载，否则运行 `LensRunner`（复用已落盘 lens 输出）；随后记录 `LENS_DONE` 与 bundle sha256。
  - `LENS_DONE`：校验 `bundle_path` 不逃逸任务目录、`bundle_sha256` 匹配后显式加载该候选 bundle，直接进入结果处理，不重新拉起 lens。
  - `PATCHED_WAITING_REGATE`：若 active artifact 仍是原 artifact，读取并校验 `revised-artifact.json` 后重试 `revise_artifact`（幂等，不重新应用补丁）；若 active artifact 已是修订 artifact，加载 bundle 记录 Verify PASS 并收尾（不重跑 lens/gate）；否则 fail closed。
  - `FINALIZED`：无额外动作。重复启动对已终态/已完成 phase 幂等。
- 终态：仅在 `DONE`/`BLOCKED_FOR_HUMAN` 且 `notification.pending` 时投递一次终态简报（`format_brief(..., max_chars=profile.governance.terminal_brief_max_chars)`，1..150）；投递失败保持 pending 并打印 stderr，后续运行用同一 `event_id` 重试；成功后调用 `board.mark_notified`（terminal commander 授权）与 `control_store.mark_terminal_notified`。`boss_active=false` 或 `quiet_when_human_away=true` **只抑制进度通知，不抑制终态简报**（终态简报仍必须投递一次）。取消/替代任务不发通知。

### 11.5 CLIAdapter 协作扩展

- 构造参数新增 `lens_cmd` 与 `process_tracker`；提供 `lens_cmd` 时 `spawn_subagent("lens", ...)` 可用；verifier/lens 均使用沙箱 `cwd` 且在 stdin payload 中剥离 `artifact.summary`。
- 配置 `process_tracker` 时以 `Popen(..., start_new_session=True)` 和 `AGENT_BLACKBOARD_PROCESS_TOKEN` 环境变量启动子进程（JSON 命令与 `notify_cmd` 一致），记录 pgid/start_time/token 并注册到控制面；超时 `killpg` 终止进程组并清理注册；未配置 tracker 时保持旧 `subprocess.run` 语义。
- 通知去重：`outbox` 文件按 `event_id` 扫描跳过已存在事件（原子写/锁）；`notify_cmd` 使用同目录 `<stem>.ledger.jsonl` 持久账本，在持有账本锁时先检查事件是否已存在、执行命令成功后才写入账本记录，跨 adapter 实例/重启对同一 `event_id` 至多投递一次；命令失败不写账本，允许重试。
- 环境白名单与信任边界：由 `CLIAdapter` 启动的受信任 `claude_worker.py` 进程继承 runner 环境与 `BENCH_*`/`CODYNC_HOME`；`claude_worker.py` 再启动外部 `claude` 进程时使用严格 allowlist 环境（基础运行时、locale/XDG、代理/CA、Windows 必要项与 `CLAUDE_*`/`ANTHROPIC_*` 命名空间），剔除嵌套 Claude 会话标记以及 `AWS_*`/`GITHUB_TOKEN`/`GH_TOKEN`/`OPENAI_API_KEY` 等无关/敏感变量。`--permission-mode bypassPermissions` 仅允许用于受信任的内部 spec/bot 输入，不是 OS/容器隔离机制，禁止用于不可信外部仓库/输入。

### 11.6 兼容边界

- legacy v0.1.0 任务（无 `collab/marker.json`/`control.json`）行为不变，不创建控制面文件；legacy 无 control 父任务的只读兼容行为保持原实现。
- 仓库中只保留根共享 `schemas/team-profile.schema.json` 这一份 Team Profile Schema；`extensions/blackboard/` 与 `extensions/bpc.manage/` 下不存在第二份同名/不同构 profile Schema，示例统一位于 `schemas/examples/`。
- 受控任务缺 marker/control、损坏、终态冲突或取消 fence 命中均 fail closed；不静默降级到旧路径。
- v0.4.0 不修改 `extensions/outreach` 或 `codync-host`；协作层保持 stdlib-only、UTF-8 无 BOM/LF。
