# blackboard

`blackboard` 是 codync-diy 的 L7 协作执行层扩展（0.5.0）：基于共享黑板与确定性门禁的 Agent 开发协作状态机。它用结构化工件、确定性门禁、独立复验和人类升级流程，把开发任务变成可验证的交付过程；0.4.0 起增加团队治理、任务控制、lens 审阅/直接补丁与可恢复的高速协作运行器。

## 适用范围（opt-in）

- 面向中大型、高可靠要求的开发任务，不是所有小任务的默认方案；小任务直接执行即可。
- 与已退役归档的 `outreach` 解耦，独立可用；需要通知人类时可选通过 `adapters/` 接入。协作契约使用 Codync 2.66.1 原生 `send_message` / `add_task` threads / `publish_artifact`；`CodyncOutreachAdapter` 仅作为通用 legacy bridge 保留，outreach 运行时已退役，不再是 active 依赖路径。
- 团队 profile 为可选配置：使用高速协作层时默认读取 `~/.codync/diy/team_profile.json`；它是仓库根共享层 `schemas/team-profile.schema.json` 定义的单一份 `bpc.manage/v1` 配置，由 `bpc.manage`、`blackboard` 与根投影共同消费，黑板的协作运行配置位于同一个 profile 的 `blackboard` 块中（`blackboard` 加载运行时要求该块存在；仅用 bpc.manage 编译的 profile 可省略）。示例见 `schemas/examples/team_profile.example.json` 与 `schemas/examples/team_profile.legacy.example.json`。profile 必须使用中性占位 ID（如 `admin-bot`、`lead-bot`、`worker-1`、`lens-1`），`transport` 两个开关必须为 `false`；`VERDICT_ONLY` lens 的 `allowed_patch_globs` 必须为空，`DIRECT_PATCH` lens 必须非空且每项必须属于低风险 allowlist `README.md` / `docs/**`（根 `core/profile.py`、`validate_role_lens` 与共享 Schema 同步强制）。

## 根入口 `codync-diy collab run`

在目标仓库干净工作树中运行真实 `claude` CLI 驱动的多角色协作：

```bash
./codync-diy collab run \
  --repo /abs/path/to/clean/repo \
  --spec /abs/path/to/spec.json \
  --codync-home "$CODYNC_HOME"
```

- Preflight（不创建任务即失败，退出码 `2`）：先解析仓库 git common dir 并在 `<git-common-dir>/codync-collab.lock` 获取非阻塞独占锁（含 linked worktree 共享同一 common git dir；锁忙输出 `PRECHECK_FAILED` 且不创建任务/不启动 worker），随后校验 Spec（schema `1.1.0`）、team profile、`--repo` 为 git 工作树根且工作树干净、当前分支非 detached、`HEAD == spec.workspace.base_commit`、`spec.workspace.repo_root` 与 `--repo` 规范化路径一致、board root 不在仓库内、`claude` 可执行文件存在；独占锁持有至任务运行、合回、失败恢复与报告写入完成，并在所有错误路径释放。
- 执行：`blackboard/collab_runner.py` 通过 `CLIAdapter` 调用 `benchmarks/claude_worker.py`，developer 使用真实 `claude` 实现并提交到开发分支，lens 并行在独立沙箱运行；`VERDICT_ONLY` 只裁决，`DIRECT_PATCH` 在临时副本中直接编辑并由 worker 计算 git diff，随后经 `validate_patch` 的 allowed/frozen globs 校验、应用与修订。`DIRECT_PATCH` 的 `allowed_patch_globs` 仅允许 `README.md`/`docs/**`；`LensRunner` 将所有 DIRECT_PATCH lens 的 allowed globs 并集写入每个 lens payload/`lens.json`/`state.lens` 的 `direct_patch_globs`，VERDICT_ONLY prompt 说明这些路径归并行 DIRECT_PATCH lens 所有、本身不是 verdict-blocking defect（仅为提示性抑制，模型仍可能 BLOCK，空补丁也可能遗留文档缺陷）。后端仅在所有 lens 通过后应用 direct patch；同轮机械 re-gate 是终态，不会对修订后的最终产物再跑第二轮 VERDICT_ONLY。
- 合回：仅在 `HighSpeedRunner` 返回 `DONE` 后显式 checkout 目标分支并调用 `merge_patch_back`（`--ff-only`）；checkout 失败或 `merge_patch_back` 抛错同样标记 `MERGE_FAILED` 并调用 `_restore_target_clean` 清理未提交产物、恢复干净的目标分支与工作树（restore 错误追加到报告），同时保留已提交的开发/补丁分支供审计；`BLOCKED_FOR_HUMAN`/错误会清理未提交的 worker 产物并恢复干净的目标分支，同时保留已提交的开发/补丁分支供审计。
- 结果：stdout 单行 JSON 与 `$CODYNC_HOME/blackboard/tasks/<task_id>/terminal_report.json` 记录 `status`（`DONE`/`BLOCKED_FOR_HUMAN`/`MERGE_FAILED`/`ERROR`/`PRECHECK_FAILED`）、`state`、`final_artifact`、`merge_back`、分支/HEAD/工作树状态、最近 verdict 与审阅包摘要；退出码 `0` DONE+已合回、`1` 阻塞/合回失败/错误、`2` preflight/用法错误。
- 可用 `COLLAB_CLAUDE_BIN`（或 `BENCH_CLAUDE_BIN`）覆盖 `claude` 路径，`--timeout` / `COLLAB_CLAUDE_TIMEOUT` 控制单 worker 超时；外部 `claude` 子进程使用严格白名单环境（见下方隔离说明），嵌套 Claude 会话标记会被剥离。

## 隔离说明

- 隔离是面向内部可信环境的协作式隔离，用于防止上下文与提示污染。
- 协调器是唯一写黑板进程，门禁默认在 `git archive` 干净树（无 `.git`）中执行；Spec 可选 `gate_git_metadata: true` 时只初始化一个仅含当前快照树的单提交合成 `.git`，不挂载/复制宿主真实 `.git`（无历史、无 remote、无黑板路径）。复验/lens 沙箱始终不含 `.git` 与黑板状态。
- 不提供容器或操作系统级强制隔离，不用于对抗恶意代码或敌意环境。
- 环境白名单与信任边界：外部 `claude` 进程由 `claude_worker.py` 以严格白名单环境启动（基础运行时、locale/XDG、代理/CA、Windows 必要项与 `CLAUDE_*`/`ANTHROPIC_*` 命名空间；剔除嵌套会话标记及 `AWS_*`/`GITHUB_TOKEN`/`GH_TOKEN`/`OPENAI_API_KEY` 等无关/敏感变量）；由 `CLIAdapter` 启动的受信任 `claude_worker.py` 进程仍继承 runner 环境与 `BENCH_*`/`CODYNC_HOME`。`--permission-mode bypassPermissions` 仅适用于受信任的内部 spec/bot 输入，不是 OS/容器隔离机制，禁止用于不可信外部仓库/输入。
- 进程树跟踪与清理依赖 Linux `/proc` 与进程组；仅用于正常取消/替代任务时的子进程回收。

## 文档与结构

- `core/`：状态机、校验、门禁执行器、协调器、团队 profile 校验、任务控制与高速协作执行器；规格见 `core/board-state-machine-spec.md`
- `core/validation.py` / `core/board.py`：既有六状态机、`ARTIFACT_REVISED` 修订迁移、取消 fence 与控制面授权
- `core/team_profile.py`：仓库根 `core/profile.py` 的兼容门面，提供共享 `bpc.manage/v1` profile 的运行时规范化与严格校验（治理 admin/lead、workers、lenses、transport、标识符全局唯一、黑名单/JSON 重复键拒绝）；动作授权采用 commander-first：传入 `control` 时所有任务级 `LEAD_ACTIONS`（含 `terminal_brief`）统一硬校验 `actor_id == control["commander_id"]`，仅 admin 的紧急控制面动作 `force_cancel` / `emergency_supersede` 例外；未传 `control` 时 admin 在 lead 在场时仍不可执行 lead 动作。
- `core/task_control.py`：每任务 `collab/marker.json`、`control.json`、哈希链 `control-history.jsonl`；commander handoff、supersede、admin 授权的幂等 `cancel_task`、进程注册/清理、与黑板终态同步
- `core/lenses.py`：lens 输出/缺陷/审阅包校验、确定性 patch 路径推导与边界/冻结检查、隔离沙箱并行审阅、direct patch 应用；运行期自审防护（lens `session_id != producer_session_id`、lens bot != artifact producer，复用已落盘输出时同样复核；审阅包中自审 bot 的 exit 2 必须携带并通过持久化输出 sha256 校验的合成 `lens-self-review` 标记）；显式 `merge_patch_back`（clean worktree 检查 + `--ff-only`，绝不隐式 `reset --hard`）与 `gc_patch_branches`；`core/patch_maintenance.py` 提供 `merge-back`/`gc-branches` CLI
- `core/collaboration.py`：`HighSpeedRunner` / `run_high_speed_task`；developer 反馈、lens 复验、直接补丁修订、按 phase 崩溃恢复、至多一次终态简报（终态简报可带 spec 标题与短 commit SHA）；`DONE` 结果附带 `final_artifact`（`artifact_id`/`commit_sha`/`branch`/`repo_root`），调用方显式开启 `auto_merge_back` + `merge_back_target` 时才自动 ff-only 合并回目标分支
- `schema/`：Spec / Artifact / Verdict 契约；共享 Team Profile Schema 位于仓库根 `schemas/team-profile.schema.json`；`core/schemas/`：State / History Event；`adapters/`：CLI 与通知适配器
- `collab_runner.py`：根入口 `collab run` 的独立子进程执行器（避免根 `core` 与黑板 `core` 的导入遮蔽），负责 preflight、任务创建、真实 CLI worker 接线、显式 `merge_patch_back` 与结构化终态报告
- `benchmarks/`：双仓对照基准工具，其中 `claude_worker.py` 支持 developer/lens worker（lens 支持 `VERDICT_ONLY` 与 `DIRECT_PATCH`）；`profiles/`：部署侧协作文档（共享 profile 示例在根 `schemas/examples/`）
- 运行测试：`python3 -m unittest discover -s extensions/blackboard/tests`
- 版本记录见 [CHANGELOG.md](CHANGELOG.md)；仓库总览、分层关系与兼容信息见[根 README](../../README.md)

## 团队绑定配置（只读）

根入口 `codync-diy sync` 会把共享的 `team_profile.json` 投影为 `$CODYNC_HOME/blackboard/team_bindings.json`（Schema `codync-diy/blackboard-bindings/v1`）。`blackboard` 通过 `core/team_bindings.py` **只读**加载该文件，不写回、不依赖其他扩展：

```python
from core.team_bindings import (
    load_team_bindings, member_entry, members_for_blackboard_role, lens_bindings,
)

bindings = load_team_bindings(codync_home="/path/to/.codync")  # 文件不存在时返回 None
developers = members_for_blackboard_role(bindings, "developer")  # 黑板角色：coordinator/developer/verifier
lenses = lens_bindings(bindings)  # {member_key: ["verdict_only", ...]}
```

文件内容来自 `team_profile.json` 的成员 `governance_role` 与 `capabilities`：

- `admin` / `lead` → `blackboard_roles` 含 `coordinator`；
- 含 `worker:*` 能力 → `developer`；
- 含 `lens:*` 能力 → `verifier`，并在 `lenses` 中列出 lens 名称（`capability` 冒号后部分）。

加载器只做只读校验与查询：文件缺失返回 `None`；文件不可读、JSON 非法、`schema` 不符或成员条目畸形抛出 `TeamBindingsError`，不会把损坏文件当作“无绑定”。绑定文件由 `codync-diy check` 与投影状态做 hash 一致性校验；`blackboard` 自身不维护第二份配置。
