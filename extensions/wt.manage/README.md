# wt.manage

按 bot / task 确定性管理 git worktree 的轻量生命周期扩展（L3 workspace lifecycle）。所有状态保存在 `$CODYNC_HOME/diy/` 下的租约账本与锁文件中，不依赖第三方包，只使用 Python 3.12 标准库、Git CLI 与（可选）AM 可执行文件。目标平台为 POSIX/Linux（路径、符号链接与权限语义按 Linux 校验）；Windows 主机请通过 WSL 运行。

## 配置

在共享 `team_profile.json`（Schema `bpc.manage/v1`）中可选添加两个顶层字段：

```json
{
  "schema": "bpc.manage/v1",
  "company": { "id": "example-org", "name": "Example Org" },
  "members": { "...": "..." },
  "worktree_root": "~/worktrees",
  "projects": {
    "demo": {
      "repo": "~/src/demo",
      "default_branch": "main",
      "remote": "origin",
      "am": "auto",
      "am_bin": "am",
      "fetch": true,
      "retention_hours": 24,
      "zombie_hours": 24,
      "bootstrap_links": [
        { "source": "config/local.json", "target": "ignored/local.json", "mode": "symlink", "optional": true }
      ]
    }
  }
}
```

- `worktree_root`：非空字符串，最长 1000，绝对路径或以 `~/` 开头，不含 NUL/控制字符或 `..` 段；未配置时运行时默认 `~/worktrees`。
- `projects`：项目 slug 到项目对象的映射。`repo` 必填，语义同 `worktree_root`。
- 项目可选字段默认值：`default_branch="main"`（git 分支名语法）、`remote="origin"`、`am="auto"`（`auto|required|off`）、`am_bin="am"`、`fetch=true`、`retention_hours=24`、`zombie_hours=24`（整数 1..8760）、`bootstrap_links=[]`（最多 64 项）。
- `bootstrap_links` 项必填 `source`/`target`，可选 `mode="symlink"`（`symlink|copy`）与 `optional=false`。两者都是仓库内相对 POSIX 路径，拒绝绝对路径、`..`、`.` 段与 `.git` 段；`source` 允许缺失（仅当 `optional=true`）。
- 未知字段与错误类型都会被共享 `core/profile.py` 拒绝；没有这两个字段的旧 profile 保持完全兼容。

## 命令

统一入口为 `codync-diy wt <subcommand>`（也可直接运行 `python3 extensions/wt.manage/wt_manage.py <subcommand>`）：

```bash
codync-diy wt open --project demo --bot worker-one --task task-1 \
  [--mode dev|verify] [--base main] [--ref <sha-or-ref>] [--no-fetch] \
  [--profile FILE] [--codync-home DIR] [--json]
codync-diy wt list [--all] [--project P] [--profile FILE] [--codync-home DIR] [--json]
codync-diy wt close --task task-1 [--project P] [--bot B] [--abort] [--force] [--delete-branch] \
  [--profile FILE] [--codync-home DIR] [--json]
codync-diy wt doctor [--project P] [--profile FILE] [--codync-home DIR] [--json]
codync-diy wt gc [--dry-run | --apply] [--profile FILE] [--codync-home DIR] [--json]
codync-diy wt hook install (--bot TARGET... | --all [--manifests-dir DIR]) \
  [--profile FILE] [--codync-home DIR] [--json]
codync-diy wt hook status (--bot TARGET... | --all [--manifests-dir DIR]) \
  [--profile FILE] [--codync-home DIR] [--json]
```

- `wt open`：确定路径 `<worktree_root>/<project>/<bot>/<task>/`。持有账本锁，先做主线守卫（repo 存在且是 git worktree、top-level 等于 repo realpath、当前分支等于 `default_branch`、`git status --porcelain --untracked-files=normal` 为空），再按配置 fetch、解析 base（优先 `refs/remotes/<remote>/<base>`，其次 `refs/heads/<base>`，最后 `<base>`，必须解析为 commit）、检查 dev 分支 `wt/<bot>/<task>` 不存在、创建唯一 worktree（dev 带 `-b`，verify 用 `--detach`）。`--ref <sha-or-ref>` 仅允许 `--mode verify` 且与 `--base` 互斥，语法校验与 `--base` 相同（非空、<=250 字符、无控制字符、不以 `-` 开头、不含 `..` 与空格）；它跳过 fetch（不做网络访问），通过 `git rev-parse --verify --quiet <ref>^{commit}` 解析为 commit，在精确 SHA 处创建 detached worktree，并把 `base_ref` 设为用户传入的 ref 字符串、`base_sha` 设为解析出的 SHA；无法解析时在创建任何内容前 exit 1。`open` **总是输出单行 JSON**，键为 `pathA`、`path`（同值）、`project`、`bot`、`task`、`mode`、`branch`、`base_ref`、`base_sha`、`am_status`、`fetch`、`links`、`warnings`；`fetch` 取值 `fetched` / `skipped_no_remote` / `skipped_disabled` / `skipped_ref`，`am_status` 取值 `ok` / `not_configured` / `disabled`，`warnings` 为非致命 AM attach 警告字符串列表（普通 open 为空列表）。
- `wt list`：只读展示活跃租约（`--all` 包含已关闭；`--project P` 仅显示指定项目），字段 `project`、`bot`、`task`、`mode`、`path`、`branch`、`status`、`created_at`、`age_hours`、`exists`、`dirty`、`merged`、`merge_state`（`unmodified` 表示 `HEAD == base_sha` 的新租约、`merged` 表示分支已并入默认分支、`unmerged` 表示尚未并入；`merged` 仅在 `merge_state == "merged"` 时为 `true`）；不获取锁、不写文件、不 fetch/prune。
- `wt close`：持锁并重新校验租约归属（项目存在、repo 匹配、路径等于确定性路径、在 root 内、不等于/不落入主线、已注册为 repo 的 linked worktree）。非 `--abort` 时要求 worktree 干净；dev 模式要求实际分支等于租约分支、默认分支存在、merged 资格满足（AM 活跃时由 AM 判定，否则 HEAD 是本地默认分支祖先）；verify 要求 detached，且非 `--abort` 时实际 HEAD 必须等于租约 `base_sha`（否则 exit 1 并提示显式传 `--abort` 丢弃 detached 提交）；`--abort` 跳过合并资格与 `base_sha` 守卫。`--abort` 只跳过合并资格检查，若 worktree 脏/不干净必须显式 `--force`，否则 exit 1 且不修改 worktree/租约；`--force` 不带 `--abort` 直接 exit 1；干净 worktree 的 `--abort` 无需 `--force`。守卫通过后原子标记 `closing`、执行 `git worktree remove`（仅 `--abort` 使用 `--force`）与 `git worktree prune`，再原子标记 `closed`（`close_reason=closed|aborted`）。移除失败（含 git 异常/超时）会把租约恢复为 `open` 并返回错误；若上次 `closing` 中断后 worktree 已不存在，重试 `close` 会安全收口租约（沿用既有收口行为，不再执行 worktree 守卫）。默认保留分支；`--delete-branch` 使用 `git branch -d`（`--abort` 时 `-D`）并记录 `branch_deleted`。非 `--abort` 的 close 末尾仅在主线干净且位于默认分支时尝试刷新：需要远端、按配置 fetch 后只解析 `refs/remotes/<remote>/<default_branch>`，仅在当前 HEAD 是该远端引用的祖先时执行 `git merge --ff-only <refs/remotes/<remote>/<default_branch>>`；本地 main 领先远端（目标 SHA 是 HEAD 祖先）返回 `main_refresh=skipped_local_ahead`、附带 warning、exit 0 且不改 main；分叉、无远端、远端引用缺失或主线脏/错分支都跳过并记录 `main_refresh` 与 `warnings`。`wt close` 绝不合并 feature 分支，也绝不 force/checkout；`--abort` 直接跳过 main refresh。
- `wt doctor`：严格只读（`--project P` 仅诊断指定项目）。加载 profile 与账本（缺失账本视为空；损坏账本 exit 2）。逐个注册项目检查主线是否 dirty / 不在默认分支、解析 `git worktree list --porcelain`，报告 `wild_worktree`、`zombie_worktree`（open 租约、干净且已合并/未修改且年龄超过 `zombie_hours`）、`lease_missing_worktree`、`lease_path_invalid`（错误）、`lease_closing_incomplete`、`worktree_branch_mismatch`、`prunable_worktree`。不获取锁、不创建任何文件、不 fetch/prune/checkout/merge/repair。核心 `codync-diy doctor` 对配置了非空 `projects` 的 profile 调用只读 helper 并在摘要中输出 `projects=N active_leases=N issues=N errors=N`；未配置项目时输出 `[skipped] wt.manage (no projects configured)`。
- `wt gc`：默认与 `--dry-run` 严格只读，`--apply` 才修改；`--dry-run` 与 `--apply` 互斥。候选条件：open 租约、已注册 worktree 存在且干净、HEAD 是默认分支祖先、年龄 >= `retention_hours`、dev 分支匹配（verify 需 detached）。`--apply` 持锁并在移除前立即重新校验，原子标记 `closing`、非强制 `git worktree remove` + prune、标记 `closed`（`close_reason=gc`），保留分支；失败恢复为 `open` 并报告；任一失败 exit 1。
- `wt hook install|status`：为 Codync 托管 bot 的固定 workspace 写入/校验极薄 Claude 委托 hook（`<workspace>/.claude/settings.local.json`）。`--bot TARGET` 可重复，按宿主只读 DB（`$CODYNC_HOME/codync.db`）解析 bot id/name 与其 workspace；`--all` 从部署 manifest 的 `deploy.target` 解析全部托管 bot；未显式指定时拒绝执行。install 保留已有 settings 与环境字段，仅覆盖三个事件（`PreToolUse` / `PostToolUse` / `Stop`）的 `am hook-dispatch --host claude --event <Event> --auto-resolve-repo` 委托项，原子写入 `0600`；status 只读报告 `installed`/`missing_events`。遇到符号链接、非对象 JSON、非法 `hooks` 结构或无法解析的 bot/workspace 时 fail closed。 install 可选 `--am-bin <path>` 指定要固定的 `am` 可执行文件（默认从当前 PATH 解析 `am`）；解析成功时把其目录置于该 settings `env.PATH` 首位（若原本无 PATH 则补充继承的 PATH 作为其余部分），确保 bot 会话里的薄 hook 调用到对应 AM 版本；找不到 `am` 时给出 warning 而不阻塞写入。

## 退出码

- `0`：成功 / 诊断无问题 / gc 无失败；`wt close` 的 `skipped_local_ahead` 也是成功（exit 0）。
- `1`：输入校验、清理或策略守卫拒绝（主线 dirty 或分支不对、路径已存在或越界、重复活跃租约、`--ref` 用于 dev 或与 `--base` 混用、`--force` 未配 `--abort`、auto 模式下主线有 `.am/project.json` 但 base 缺失、未忽略的 bootstrap 目标、AM attach 非挂载类 rc1 警告之外的 exit 1（含非 `status=error` 的 host/git_hook exit 1、无结构化报告且 rc1 的 attach）、未合并或 dirty 的 close、verify `base_sha` 不一致、AM status topology 阻塞或 AM close 检查拒绝、doctor 发现问题、gc 失败）。
- `2`：运行条件或状态不可判定（profile 缺失、损坏账本且绝不覆盖、缺少 git、git 超时、fetch 失败、`am=required` 但 base/worktree/main 缺少 `.am/project.json`、AM 可执行文件缺失/超时/help 探测意外失败/输出非 JSON 对象、AM attach rc2/JSON `exit_code=2`/畸形 JSON/无效 `exit_code`/host 或 git_hook 挂载失败/内嵌 doctor `exit_code=2`、AM status rc2/畸形 JSON/无效 `exit_code`/缺失或畸形 topology 或字段、锁超时、doctor 发现错误级问题、git 不可用）。

## 不变量与安全规则

- **主线守卫**：`wt open` 以主线干净且在默认分支为前提，且主 checkout 路径不得与 worktree 路径重叠；`wt close` 不要求主线干净/在默认分支，仅在主线满足该条件且非 `--abort` 时尝试将默认分支 checkout 严格快进到 `refs/remotes/<remote>/<default_branch>`（本地领先时 `skipped_local_ahead`，不改 main），绝不把 feature 分支合入 main（有 AM 时 feature→main 的合入审批归 AM merge governance）；`wt gc` 只依据租约与 worktree 自身的 clean、merged、retention 条件。
- **确定性路径**：`<worktree_root>/<project>/<bot>/<task>/` 是唯一合法路径；路径必须真实位于 worktree root 内，所有校验都使用 `resolve_path_checked` / `path_is_within` 防止符号链接逃逸。
- **失败只清理本次创建物**：创建后任意步骤失败（AM attach/doctor 引导、bootstrap link、账本写入）只移除本次 invocation 创建的 worktree 和新分支，然后执行 `git worktree prune`，不影响其他租约；任何 AM 失败都不会写入租约。
- **账本单一提交点**：`open` 最后一步才原子写入租约；文件与锁均为 `0600`；损坏账本 fail closed（exit 2）且从不覆盖；账本记录 shape 严格校验（字段、类型、状态枚举、UTC `...Z` 时间戳、链接状态）。
- **严格只读路径**：`wt list`、`wt doctor`、`wt gc`（默认/dry-run）与核心 `codync-diy doctor` 的 worktree 检查不写文件、不获取账本锁、不 fetch/prune/checkout/merge。
- **分支保护**：dev 分支 `wt/<bot>/<task>` 创建前必须不存在；close 默认使用非强制 `worktree remove` 与 `git branch -d`；只有显式 `--abort --force` 才允许强制清理脏 worktree，且 `--force` 不能单独使用。
- **一律受控退出**：缺失 git、git/AM 超时、非法 JSON 均映射为受控 exit 2，不输出 traceback。

## AM 钩子机制

所有 AM 子进程调用共用同一执行 helper：`PATH` 前插 `am_bin` 所在目录、超时 60 秒。严格 `_am_check_json` 继续用于无 attach 回退的 `doctor` 与 `worktree check-close`：进程退出码按三值语义传递（1 → exit 1，2 或 >2 → exit 2），进程退出 0 时 stdout 必须是 JSON 对象，若其 `exit_code` 为 1 或 2 则映射为对应退出码；非 JSON/非对象一律 exit 2，非零进程退出码优先于 JSON 内容。attach 与 AM v0.6.2 status 回退使用下文各自的结构化解析器与警告语义。

open 阶段探测规则：调用 `[am_bin, "attach", "--help"]`，rc=0 视为支持该子命令；rc!=0 且输出包含可识别的未知子命令标记（`invalid choice` / `unknown command` / `no such command` / `invalid subcommand` / `unrecognized command`）视为不支持；超时、OSError 或其他意外 help 失败一律 exit 2，绝不静默降级。`--mode` 能力由帮助输出中可识别的选项/用法声明判断：正则识别行首带可选 `usage:` 前缀的选项行，包括 `-m, --mode`、`--mode`、`[--mode` 等声明形式，不匹配正文中的子串。

对每个项目按以下顺序判断 AM 预期：

1. `am="off"`：跳过 AM，`am_status="disabled"`。
2. 检查 base commit 是否包含 `.am/project.json`（`git cat-file -e <base_sha>:.am/project.json`）以及主线 checkout 是否存在 `.am/project.json`。
3. `am="required"` 且 base 不含 `.am/project.json` → fail closed，在创建 worktree **之前** exit 2；`am="auto"` 且主线存在 `.am/project.json` 但 base 不含 → 在创建前 exit 1；`am="auto"` 且两边都没有 `.am/project.json` → 完全不调用 AM，按普通生命周期继续，`am_status="not_configured"`。
4. 若 base 含 `.am/project.json` 且 `am != off`：创建前解析 `am_bin`（绝对路径/`~/` 需存在且可执行，否则 `shutil.which`），缺失则 exit 2。创建后执行自适应引导：
   - 探测 `attach --help` 支持且帮助声明 `--mode`（AM v0.7.0+）：调用 `[am_bin, "attach", "--repo", <dest>, "--mode", <mode>, "--actor", <bot>, "--task-id", <task>, "--local", "--json"]`，其中 verify→`readonly`、dev→`dev`。
   - 支持 `attach` 但无 `--mode`（AM v0.6.2）：只调用 `[am_bin, "attach", "--repo", <dest>, "--local", "--json"]`，不再额外调用 doctor。
   - 不支持 `attach`：回退调用 `[am_bin, "doctor", "--repo", <dest>, "--json"]`（保持严格 `_am_check_json` 三值退出码/JSON 校验）。
   attach 结果解析：进程 rc2 或非法 rc、非 JSON 对象、非法或布尔 `exit_code`、JSON `exit_code=2`、host/git_hook 挂载失败（`status=="error"` 或 `exit_code!=0`；仅普通非 error exit 1 映射 exit 1，其余 exit 2）、内嵌 `doctor.exit_code=2` 均回滚并清理本次创建的 worktree 与新分支并 prune，随后以对应退出码退出；host `unsupported_local`/`skipped` 与 `git_hook` `skipped`/`ok` 在 `exit_code==0` 时视为成功。attach 进程 rc0/1（不削弱进程 rc 与 JSON `exit_code`，取较大值）的非挂载类警告收集顶层 `warnings` 与 `doctor.notes`（去重保序）并写入 open JSON 的 `warnings`；结构化 attach 报告（至少包含 `hosts`/`git_hook`/`doctor`/`warnings` 之一）在 rc1 时作为非致命警告接受，否则 rc1 仍拒绝；内嵌 `doctor.exit_code=1` 仅警告不回滚。成功后 `am_status="ok"`。
5. 否则 `am_status="not_configured"`。

close 阶段资格判定（`_verify_close_eligibility`）：仅当 `am != off` 且 worktree 或主线 checkout 存在 `.am/project.json` 时启用；`am="required"` 但两边都不存在 `.am/project.json` → fail closed exit 2；启用时解析 `am_bin`，不可用则 exit 2。随后探测 `[am_bin, "worktree", "check-close", "--help"]`（同一探测分类）：

- 支持 `check-close`：调用 `[am_bin, "worktree", "check-close", "--repo", <path>, "--json"]`，严格采用其三值退出码/JSON `exit_code`；此时取代本地 dev 祖先合并检查（仍保留 worktree 干净、分支匹配、verify detached 与 HEAD==`base_sha` 守卫）。
- 不支持 `check-close`（AM v0.6.2 回退）：先要求 worktree 干净（复用同一 clean 语义，脏则拒绝），再调用 `[am_bin, "status", "--repo", <path>, "--json"]`，使用专用 status 解析器：进程 rc0/1 均接受（不削弱进程 rc 与 JSON `exit_code`，rc1 不被 JSON 0 降级），其 `topology.worktrees` 必须为列表且每个 entry 都是含非空字符串 `path` 的 dict（即使是无关 entry 也 fail closed），用 realpath 精确匹配当前 worktree 且必须恰好一条；匹配 entry 的 `bare`、`prunable`、`clean`、`unlanded` 四字段必须全部存在且为真实 JSON 布尔值。`bare=true`、`prunable=true`、`clean=false` 或 `unlanded=true` 以 exit 1 阻塞 close；缺失/畸形 topology、entry、字段或路径、rc2、非法 `exit_code`、JSON `exit_code=2` 均 exit 2。dev 模式随后要求相对本地默认分支 `git rev-list --count refs/heads/<default>..HEAD` 为 0 或 `git merge-base --is-ancestor HEAD <default_branch>` 成立，否则以 “not merged” exit 1 拒绝。
- verify 模式不运行 dev 祖先检查，但非 `--abort` 时始终执行通用 detached 与 `HEAD==lease.base_sha` 守卫（AM v0.7 check-close、AM v0.6.2 status 回退及非 AM 路径均先运行；不一致 exit 1 并提示传 `--abort`）。AM v0.6.2 的 verify close 仅是 detached-only 校验，无法强制 readonly；需要强制 readonly 语义时必须使用 AM v0.7.0+。
- 非 AM 仓库继续使用既有本地 dev 祖先检查。`resume_closing`（租约已 `closing` 且 worktree 已移除）保持原有收口行为，不执行守卫或 AM 检查。

## Bootstrap 链接

在 AM 检查之后、写租约之前执行：

- 源路径必须相对、无 `..`/`.`/`.git`、不是符号链接，解析 realpath 后必须仍位于主线 repo 内；缺失且 `optional=false` 失败，`optional=true` 记录 `skipped_optional`。
- 目标路径必须相对且规范化，目标本身不能存在；任意已存在的父级组件不能是符号链接或逃逸出 worktree；目标必须在新建 worktree 中被 git 忽略（`git -C <dest> check-ignore -q -- <target>`），否则失败。
- `symlink` 创建指向源 realpath 的符号链接；`copy` 对文件用 `copy2`、目录用 `copytree`（目录树内出现任意符号链接即拒绝）。绝不覆盖或跟随已有目标。

## 租约账本 Schema

文件：`$CODYNC_HOME/diy/worktrees.json`（原子写入，模式 `0600`；锁文件 `$CODYNC_HOME/diy/worktrees.lock`，模式 `0600`）。

```json
{
  "schema": "codync-diy/worktree-leases/v1",
  "leases": [
    {
      "project": "demo",
      "repo": "/srv/repos/demo",
      "bot": "worker-one",
      "task": "task-1",
      "path": "/home/user/worktrees/demo/worker-one/task-1",
      "mode": "dev",
      "branch": "wt/worker-one/task-1",
      "base_ref": "refs/remotes/origin/main",
      "base_sha": "0123456789abcdef0123456789abcdef01234567",
      "created_at": "2026-01-01T00:00:00Z",
      "status": "open",
      "close_reason": null,
      "closed_at": null,
      "closing_at": null,
      "branch_deleted": false,
      "bootstrap_links": [
        {
          "source": "config/local.json",
          "target": "ignored/local.json",
          "mode": "symlink",
          "optional": true,
          "status": "created"
        }
      ]
    }
  ]
}
```

- `mode`：`dev`（需要 `branch` 字符串）或 `verify`（`branch=null`、detached HEAD）。
- `status`：`open` → `closing` → `closed`；`close_reason` 为 `null`/`closed`/`aborted`/`gc`；`closing_at`/`closed_at`/`created_at` 为 UTC ISO 时间戳并以 `Z` 结尾。
- `bootstrap_links[].status`：`created` / `skipped_optional`。
- 账本顶层只允许 `schema` 与 `leases`；任何字段缺失/未知、类型错误、时间戳非法、状态一致性错误都会被视为 malformed（exit 2），且不会被覆盖。

## 测试

```bash
python3 -m unittest discover -s extensions/wt.manage/tests -v
python3 extensions/wt.manage/tests/mutation-wt-manage.py
```
