# codync-diy

## 项目简介

codync-diy 是 Codync 的外部增强扩展集合，所有能力都运行在宿主之外，不修改 codync-host 宿主源码。本项目为社区维护的非官方项目，与 Codync 无隶属关系。

## 内置扩展一览

| 扩展 | 版本 | 解决什么 | 何时使用 |
|---|---|---|---|
| [`outreach`](extensions/outreach/README.md) | 1.0.0（RETIRED / ARCHIVED 2026-12-30） | 历史跨 bot 通信扩展；已被 Codync 2.66.1 原生 `send_message` + `rounds` + `publish_artifact` 取代，默认跳过安装与 `codync_outreach` 注册，禁止再用于生产 | 仅历史审计/迁移；legacy 安装须显式 `--enable-retired-outreach` |
| [`blackboard`](extensions/blackboard/README.md) | 0.5.0 | 基于共享黑板的开发协作状态机与高速协作层：确定性门禁、独立复验、lens 审阅/直接补丁与多点协作治理 | 中大型、高可靠要求的开发任务需要可验证交付流程时 |
| [`bpc.manage`](extensions/bpc.manage/README.md) | 0.6.1 | 常驻指令与规则编译器：配置/清单校验、多公司选择、治理模式与 scope 变量、带 `rule_id` 的四节模板合并、默认严格分层扫描、确定性编译、注册表化 `on_demand` 只读安装与安全清理、`repair-mirrors`、漂移检查、`updateBot` 下发与 `rollback` | 需要按统一配置生成、校验并发布/回滚 bot 常驻指令时 |
| [`wt.manage`](extensions/wt.manage/README.md) | 0.1.0 | 按 bot/task 确定性管理的 git worktree 生命周期：租约账本与 0600 锁、`open`/`list`/`close`/`doctor`/`gc`、主仓干净与分支守卫、AM doctor 钩子、bootstrap 忽略文件链接、只读诊断与按年龄回收 | 多个 bot 或 verify 任务需要隔离工作树并保证主仓干净与可回收时 |
| [`comm.manage`](extensions/comm.manage/README.md) | 0.2.0 | Claude Code `PreToolUse` 零转发通信拦截守卫：校验原生 `send_message`/`add_task` 的 500 字符/1600 UTF-8 字节闸门与 `[file-fallback]` 文件+摘要+路径+SHA256、MBE 角色路由与跨群隔离（含 `thread:` 只读宿主归属解析，无法解析 fail closed）、结构化委派最小 handle（含 quoted/JSON `task_id`、仅语法校验）、循环/冷却/速率守卫（profile `comm` 可覆盖）、Hook 安装/卸载/状态校验与最小 block-count audit | 需要在工具调用入队前硬阻断超限、越权路由、缺 handle 或循环调用时 |

仓库根入口 `codync-diy`（`tools/cli.py` + 可执行包装，`ops/codync-diy.py` 保留兼容转发）为 L2/L3/L4/L6/L7 的统一集成层：共享 `core/` 提供语义校验、存储/路径安全、宿主只读访问与协议 helper；根入口消费同一份 `team_profile.json`，提供 `init`、`doctor`、`sync`、`check`、`status`、`run`、`rollback`、`gc`、`collab`、`intake`、`wt`、`comm` 子命令。

## 分层关系

`outreach`（已退役归档）曾位于 L4/L5 传输层，现由 Codync 2.66.1 原生 `send_message` / `add_task` threads / `publish_artifact` 取代；`blackboard` 位于 L7 协作执行层，`bpc.manage` 位于 L2 指令编译层，`wt.manage` 位于 L3 工作区生命周期层，`comm.manage` 位于 L6 通信拦截层（`PreToolUse` 零转发守卫，不代发消息）；各扩展解耦，可独立使用，也可组合使用。根入口 `codync-diy` 通过子进程调用 active 扩展脚本，消费 `team_profile.json` 做统一投影与联检；`codync-diy wt` 提供 worktree 管理子命令，`codync-diy comm` 提供原生通信工具调用的 Hook 安装/状态/拦截入口。active 路径不再调用 outreach。

## 快速开始

前提：Linux + systemd `--user`，Python 3.12，正在运行的 `codync-host`，以及 `~/.codync/token` 和 `~/.codync/codync.db`。

```bash
git clone https://github.com/x1han/codync-diy.git
cd codync-diy
bash install-codync-diy.sh
```

默认安装打印兼容矩阵，并以 `outreach` 已退役归档跳过 outreach 安装器与 `codync_outreach` 注册，不修改 `~/.claude.json`；退出码 0 即使旧 outreach 安装器不存在。`--skip-outreach` 仅是已废弃的 no-op（会告警）；只有显式 `--enable-retired-outreach` 才恢复旧 outreach 安装与 Claude MCP `codync_outreach` 项目注册；归档的 `extensions/outreach/ops/install-codync-outreach-mcp.sh` 直接执行时还要求显式 `CODYNC_ENABLE_RETIRED_OUTREACH=1`（否则 exit 2，根 installer 仅在 legacy 分支注入该环境变量）（该模式下 `--claude-project` 可重复；`--allow-downgrade` 也只允许与该 flag 一起使用，单独使用 exit 2；`--skip-outreach` 与 `--enable-retired-outreach` 冲突 exit 2；无已配置项目时告警并给出 help 提示，exit 0）。完整参数见 `bash install-codync-diy.sh --help`。`blackboard` 是库组件，不通过 MCP 注册，按[组件说明](extensions/blackboard/README.md)使用。活跃宿主连通性由 `codync-diy doctor` 以只读本地检查（token + 127.0.0.1 端口 TCP connect）完成。

### 根入口 `codync-diy sync` / `codync-diy check`

根仓库自带可执行 `codync-diy`（在仓库根目录直接运行 `./codync-diy`；也可软链到 PATH，例如 `ln -s "$PWD/codync-diy" ~/.local/bin/codync-diy`，包装脚本按真实路径定位 `ops/codync-diy.py` 并转发到 `tools/cli.py`；也可 `pip install .` 使用 `pyproject.toml` 注册的 `codync-diy` 入口）。`pip install .` 的自包含 wheel 打包 `core/`、`tools/`、`extensions/`（blackboard、bpc.manage 脚本/模板/核心资产、wt.manage worktree 生命周期、comm.manage 通信拦截守卫，及历史归档 outreach）与 `schemas/`；投影器通过 `importlib.resources` 解析内置脚本、模板与示例 profile，在仓库 checkout 与安装包内均可用。它只依赖 Python 3.12 标准库，共享仓库根 `core/`（`profile.py`、`host.py`、`storage.py`、`protocol.py`、`projection.py`），通过子进程调用 `extensions/bpc.manage/scripts/bpc_manage.py`；active 命令不调用 outreach。

默认配置布局：

```
$CODYNC_HOME/
  diy/
    team_profile.json          # 共享组织配置（可由 --profile 覆盖）
    manifests/*.json           # 每个 bot 的 bpc.manage manifest（可由 --manifests-dir 覆盖）
    projections.json           # sync 记录的投影 hash 状态（0600）
  blackboard/team_bindings.json # blackboard 只读团队绑定投影
  bots/<bot-id>/workspace/bpc.manage/on_demand/*.md  # 默认 bot 只读 on_demand 安装路径
# legacy outreach/group_policy.json 已退役：sync 不读取、不备份、不写入，也不创建 outreach 目录
```

```bash
# 预演：校验 team_profile、编译/预演 on_demand 安装、展示投影计划，不写文件
./codync-diy sync --dry-run

# 实际同步：校验 → 驱动 bpc.manage 安装只读 on_demand 文档 → 投影 blackboard/team_bindings.json
# → 写入 diy/projections.json（outreach 输出 [skipped] outreach (retired) 并记录 {"retired": true}）
./codync-diy sync --codync-home "$CODYNC_HOME"
# 要求 profile 含 blackboard 块并执行完整黑板块校验
./codync-diy sync --require-blackboard --codync-home "$CODYNC_HOME"

# 可选：同时通过宿主公开 updateBot API 应用编译后的常驻指令
./codync-diy sync --apply --codync-home "$CODYNC_HOME"

# 联检：bpc.manage validate/check-live + 投影 hash 一致性；outreach 报告 [skipped] outreach (retired)
./codync-diy check --codync-home "$CODYNC_HOME"
./codync-diy --version
./codync-diy --help

# 诊断：只读本地宿主连通性、DB schema、投影/编译漂移、on_demand、retired timer 与 intake timer/LATEST
./codync-diy doctor --codync-home "$CODYNC_HOME"
# 只读 I/O 治理审计：不跑宿主 HTTP/sync/timer，不写 DB 或发消息
./codync-diy doctor --audit-io --hours 24 --codync-home "$CODYNC_HOME"
# 只读保存主群自最近完成 agent 回复以来的人类消息批次（单条字节精确，多条带 seq 帧合并；不写库）
./codync-diy intake save --codync-home "$CODYNC_HOME"
./codync-diy intake save --group <group-id-or-name> --seq 42 --out /path/outside/repo/review.md
# 只读增量同步：首次用 --bootstrap-last-seq N 建立水位（扫描严格 seq > N），之后由 timer 周期调用
./codync-diy intake sync --bootstrap-last-seq 100 --codync-home "$CODYNC_HOME"
./codync-diy intake sync --codync-home "$CODYNC_HOME"
# 只读预演：报告 would_archive/would_skip 与汇总，但不创建目录/锁/状态/LATEST/归档、不改权限或 mtime
./codync-diy intake sync --dry-run --codync-home "$CODYNC_HOME"
# 初始化目录与示例 profile / 查看投影状态 / 直接转发 bpc.manage
./codync-diy init --codync-home "$CODYNC_HOME"
./codync-diy status --codync-home "$CODYNC_HOME"
./codync-diy run validate-profile --profile "$CODYNC_HOME/diy/team_profile.json"
# 黑板多角色协作：干净工作树 + Spec JSON，驱动真实 claude CLI 并显式 ff-only 合回
./codync-diy collab run --repo /abs/path/to/clean/repo --spec /abs/path/to/spec.json --codync-home "$CODYNC_HOME"
# 回滚与清理旧快照
./codync-diy rollback --snapshot /path/outside/repo/snapshot.json --dry-run
./codync-diy gc --state-dir "$CODYNC_HOME/bpc.manage/state" --keep 20 --dry-run
# worktree 生命周期：打开（输出 JSON）、只读列表/诊断、关闭与回收
./codync-diy wt open --project demo --bot worker-one --task task-1 --codync-home "$CODYNC_HOME"
./codync-diy wt list --codync-home "$CODYNC_HOME" --json
./codync-diy wt doctor --codync-home "$CODYNC_HOME"
./codync-diy wt close --task task-1 --codync-home "$CODYNC_HOME"
./codync-diy wt gc --dry-run --codync-home "$CODYNC_HOME"
./codync-diy wt gc --apply --codync-home "$CODYNC_HOME"
```

- `sync` 细节：
  - 非 `--dry-run` 的 `sync` 在解析后的 `$CODYNC_HOME` 内持有独占文件锁（`--dry-run` 不获取锁、不写文件）；锁超时映射为受控退出码 `2`（无 traceback，路径脱敏）。
  - 先调用 `bpc.manage validate-profile` 校验 `team_profile.json`，再对每个 manifest 调用 `install-on-demand`；非 `--dry-run` 时继续调用 `validate` 校验已安装 `on_demand` 目标并记录 `compiled_sha256`。指定 `--apply` 时再调用 `apply`（仅经宿主 `POST /api/updateBot`）。
  - `on_demand` 安装根优先用 manifest 的 `on_demand_install_root`；否则只读读取 `$CODYNC_HOME/codync.db` 中匹配 `deploy.target` 的 bot `config.cwd`，再回退 `$CODYNC_HOME/bots/<bot-id>/workspace`。安装目标为 `<install-root>/bpc.manage/on_demand/<id>.md`（只读 `0444`）。
  - `outreach` 已退役归档：`sync` 不读取、备份或写入 `$CODYNC_HOME/outreach/group_policy.json`，不会调用 outreach；dry-run 与实际运行都输出 `[skipped] outreach (retired)`，并在 `diy/projections.json` 记录 `"outreach": {"retired": true}`。
  - `blackboard/team_bindings.json`（Schema `codync-diy/blackboard-bindings/v1`）由成员 `governance_role` 与 `capabilities` 生成：`admin`/`lead` → `coordinator`，`worker:*` → `developer`，`lens:*` → `verifier` 与 `lenses` 列表。`blackboard` 通过只读加载器 `extensions/blackboard/core/team_bindings.py` 消费；文件不存在返回 `None`，损坏抛 `TeamBindingsError`。profile 含 `blackboard` 块或传入 `--require-blackboard` 时执行完整黑板块校验并投影；缺少该块且未要求时跳过投影，输出 `[skipped] blackboard (not configured)` 并在状态中写 `"blackboard": {"skipped": true}`。
  - 投影器先预渲染 blackboard/state 字节与 hash，再用共享独占备份（`atomic_exclusive_backup`，同秒冲突追加 `-1`/`-2` 且绝不覆盖）创建备份，随后原子写入各输出，最后写入 `diy/projections.json` 作为提交点；在输出写入后、状态写入前崩溃时，重跑 `sync` 会收敛（已写入输出报告 `changed=no`，状态补写并在当次成功运行中如实记录备份）。
  - `--codync-home` 解析后若位于公开仓库目录树内，`sync` 拒绝写入（exit 2）。
  - `$CODYNC_HOME/diy/projections.json` 记录 `profile_sha256`、`outreach: {"retired": true}`、blackboard 文件 hash（或 `{"skipped": true}`）、每个 manifest 的 manifest/compiled hash。
- `check` 细节：串联每个 manifest 的 `bpc.manage validate`/`check-live`、`validate-profile`，校验 `team_profile.json` 与投影（team_bindings、bpc 编译/安装）的 hash 一致性，仅输出 `[skipped] outreach (retired)` 且不运行 outreach hash/preflight；支持 `--require-blackboard`；未配置 blackboard 时输出 `[skipped] blackboard (not configured)`，并兼容 `{"skipped": true}` 与 v0.5.0 的已配置状态形状。输出可读步骤摘要；退出码 `0` 全部通过，`1` 漂移/校验失败，`2` 不可判定（如缺少投影状态、宿主数据库/配置不可读）。输出与摘要不会泄露 token 或宿主机绝对路径（替换为 `[REDACTED]` / `$CODYNC_HOME` / `$REPO`）。
- `doctor` 细节：以只读本地检查验证宿主连通性（`_host.load_token(codync_home)` + `_host.get_port()` + 短超时 TCP connect `127.0.0.1:<port>`，不做宿主 HTTP 变更、不调用 outreach），只读检查 `codync.db` 的 `bots`/`entries`/`kv` 必要列，校验 profile 与 `projections.json` 的 profile/blackboard hash（未配置 blackboard 时输出相同 `[skipped] blackboard (not configured)` 且不要求该文件/状态），逐个 manifest 运行 `bpc.manage validate` 并检查 `on_demand` 可读性/编译 hash 与安装状态；outreach 报告 `[skipped] outreach (retired)`。timer 检查：退役的 `codync-outreach-deliver.timer` 在 inactive/disabled/not-found 时报告 `[retired/skipped] timer: ... retired ...`（不 FAIL）；若意外 `active` 则 FAIL，查询错误为 UNDECIDABLE。`codync-diy-intake.timer` 仍要求 active（否则 FAIL），并读取/校验 `shared/inbox/LATEST.json`（缺失/不可读/非法 exit 1 或 2；新主机需先完成 intake sync/bootstrap）。尚未首次 `sync` 的新 manifest 报告为 `[untracked]`（不判失败），已记录 manifest 字节变化才是 `[FAIL]` 漂移。`doctor --audit-io [--hours N]`（默认 24，合法 1..720，非法值 exit 2）进入独立只读审计模式：不执行宿主 HTTP、sync、rollback 或 timer 检查，仅以 SQLite `mode=ro` 读取 `$CODYNC_HOME/codync.db`，零写库、零消息发送；输出 `codync-diy doctor --audit-io (window=<N>h):` 与六项指标，仅打印角色标签/计数/比例/seq，不打印 bot 名、群名、UUID、消息正文、命令、路径或 token。指标：`admin_hot_path_ratio`（`mbe_with_lead` 活跃 lead+admin 群中 admin 消息占比 >30% 或非 admin 消息的 admin @提及占比 >30% 或 admin 消息数 > lead 消息数时 WARN；无 lead+admin 群 `ok groups=0`；`single_admin` 为 `[skipped]`）、`private_admin_receipts`（thread lane 中标题以 `message_bot` 结尾或 tool 名为 `message_bot` 且目标为 admin 的私聊回执，数量 >0 WARN 并列出最多 20 个 seq）、`main_chat_heavy_exec`（主群 `execute` 工具调用按 admin/lead/lens 计数，任一角色 >5 或启发式识别到写操作 >0 时 WARN；写操作启发式基于命令动词/重定向，忽略精确的 `2>/dev/null`、`>/dev/null`、`&>/dev/null`、`2>&1` 以及只读 `git tag` 查询形式（`-l`/`--list`/`-n`/`--contains`/`--points-at`/`--format`/`--sort`/`--verify` 等），仍识别真实文件重定向和 `git tag <name>`/`-a`/`-d` 等变更，无法测量真实耗时）、`group_task_truncated_without_artifact`（主群 `Finished:` 且 `groupTask.summary` 以省略号结尾或长度 >=201 视为截断，summary+text 中没有带扩展名的路径形态 token 视为缺少 artifact，数量 >0 WARN）、`group_bot_msg_over_byte_limit`（覆盖全部活跃多人群：未删除/未畸形、`kind=group` 且至少 3 个非空字符串成员，排除 `thread-` / `groupchat-` / `thread-room-` 前缀 id 或 `config.threadOf` 非空的 thread lane；跨群聚合，`kind=agent` 且 `data.text` 为字符串、非 `(pass)` 的消息按完整 UTF-8 字节计数，>1800 字节计数并 WARN；detail 为 `count=N roles=<sorted role:count> max_bytes=M seqs=<...>`，未知/缺失作者归为 `other`；WARN 时 count>0，仅输出角色/计数/seq 等隐私安全信息）。`stray_bot_mentions`（WARN-only；活跃非 thread 群中，`kind='agent'` 条目 author 为群成员、`data.text` 为非空且非 `(pass)` 的字符串，文本包含任一活跃群成员 `@handle`（无歧义 handle 解析，`apply_guard=False`），且不满足以下任一原生豁免时为 stray：同 `(bot_id, author, turn)` 存在同群 lane 的 `kind='tool'` `send_message` 条目（`data.tool.name == "send_message"` 或 title 为 `send_message` / 以 `_send_message` / `__send_message` 结尾，兼容字符串/JSON input），或该 `kind='agent'` 条目自身携带有效原生 request envelope `data.request`（dict 且非空字符串 `id`/`from`，并有 list `to` 或 string `state`；request relay 行可与 tool 调用不同 turn）。不同 turn/author/group 或仅同群其他 lane 的 tool 不豁免；malformed/任意 `data.request` 不豁免。detail 为 `ok count=0` 或 `WARN count=N seqs=<...>`，不打印正文/名字等隐私信息）。常规 `doctor` 中 `wt.manage` 外部项目 findings（code 1）默认报告为 `[WARN] wt.manage` advisory 不阻断返回 0（`--strict-wt` 恢复为 FAIL），`wt.manage` 诊断/工具错误（code 2）始终阻断。退出码：无 FAIL/UNDECIDABLE 为 0（允许 WARN），`[FAIL]` 为 1，缺失/歧义前置条件或角色/群解析歧义为 `[UNDECIDABLE]` exit 2。成功/警告输出末尾为 `codync-diy doctor --audit-io: ok (warnings=N)`；`--audit-io` 模式不执行上述 timer/intake 检查，常规 `doctor` 包含 `intake-timer`、`intake-latest` 与 `_host_connectivity_check`。
- `intake save [--group ID|NAME] [--seq N] [--out PATH] [--codync-home DIR] [--profile FILE]` 细节：严格只读打开 `$CODYNC_HOME/codync.db`（`mode=ro`，不写库、不调用宿主 API），用单次流式游标遍历 `SELECT seq, kind, created_at, data FROM entries WHERE bot_id = ? ORDER BY seq`（不 `fetchall()`），连接在所有路径关闭。`--group` 匹配唯一未删除/未畸形 `kind=group` 行的 `id` 或精确 `config.name`（不限制成员数）；未给 `--group` 时从 profile（默认 `$CODYNC_HOME/diy/team_profile.json`）读取 `blackboard.primary_group`，用共享活跃群解析（成员列表至少 3 个非空字符串）唯一匹配，缺失/歧义/无 blackboard 或 primary_group 均 exit 2。未给 `--seq` 时选择“未回复的人类批次”：在解析出的群内找最近一条已完成 agent 行（`kind='agent'`、合法 dict data、`data.get("final") is True`、且 `text.strip() != "(pass)"`；缺失/非字符串 text 仍算已完成），收集其后按 `seq ASC` 排列的全部人类 `kind='user'` 行；没有已完成 agent 时从 seq 0 起收集。默认跳过 malformed/non-dict 行、非字符串 `clientNonce`、`data.get("from") == "host"`，以及机器工具 nonce 前缀 `outreach-brief-` / `outreach-deliver-` / `outreach-heartbeat-` / `outreach-stuck-` / `outreach-close-` / `reach-` / `speak-`（QA 专用 `probe-` / `live-smoke` 不是生产前缀，除非 host 标记否则视为人类）；边界之后的人类行若 text 非字符串或不可 UTF-8 编码则 fail closed（exit 1），不静默丢弃；边界后无候选 exit 2 且不创建文件。恰好一条人类消息时保持单条字节精确行为：内容严格等于 `data.text` 的 UTF-8 字节（不追加换行、保留原末尾换行），默认目标为 `<realpath(CODYNC_HOME)>/shared/inbox/<created_at UTC YYYY-MM-DD>-<seq>.md`，单条输出行为 `codync-diy intake save: status=saved|unchanged path="<json abs path>" sha256=<hex> seq=<seq> chars=<len(text)> bytes=<len(utf8)>`。多条人类消息按 `seq ASC` 合并，每条记录为 `<!-- codync-diy intake seq=<S> bytes=<B> -->\n` + 恰好 B 字节的 `data.text` 原始 UTF-8 字节 + `\n<!-- /codync-diy intake seq=<S> -->\n`，默认目标为 `<realpath(CODYNC_HOME)>/shared/inbox/<首条 created_at UTC YYYY-MM-DD>-<first_seq>-<last_seq>.md`，输出行为 `codync-diy intake save: status=saved|unchanged path="<json abs path>" sha256=<file hex> seq=<first>-<last> seqs=<csv> entries=<N> chars=<sum raw chars> bytes=<total file bytes>`。`--out PATH` 对单条与批次均生效（单条写原始字节，批次写合并内容到该精确路径；绝不修改自定义 `--out` 父目录权限；`--out ""` 仍按已提供路径处理）；默认目标仅当未给 `--out` 时使用，并先 `lstat` 检查 `<realpath(CODYNC_HOME)>/shared` 与 `inbox`：存在符号链接或非目录则 exit 2 拒绝，缺失则创建，POSIX 下将 `inbox` 目录强制收紧为 `0700`（已有目录同样收紧），文件保持 `0444`。`--seq` 仍为单条精确字节导出，并校验属群、`kind='user'`；对 `data.get("from") == "host"` 行与工具前缀 nonce 均 fail closed（exit 2），data malformed/non-dict/非字符串 nonce/非字符串 text/不可 UTF-8 编码 exit 1。`--out` 展开 `~`、相对路径按 cwd 解析、父目录 realpath 规范化为绝对路径并打印绝对路径。拒绝 `codync_home` 或目标位于公开仓（exit 2），拒绝目标符号链接/目录；自定义 `--out` 父目录符号链接允许且不改权限。写入在同目录写临时文件、`fsync`、`chmod 0444` 后独占硬链接发布（无硬链接文件系统回退 `O_EXCL`）；目标已存在时比较字面字节：相同返回 `unchanged`（POSIX 可写则改 `0444`），不同/非普通文件 exit 2；临时文件始终清理。
- `intake sync [--bootstrap-last-seq N] [--dry-run] [--codync-home DIR] [--profile FILE]` 细节：解析默认 profile 的 `blackboard.primary_group` 为唯一活跃群（成员列表至少 3 个非空字符串；缺失/歧义/无 blackboard 或 primary_group 均 exit 2），严格以 `mode=ro` 打开 `$CODYNC_HOME/codync.db`，不写库、不调用宿主 API/HTTP/chat，用单条流式游标查询 `SELECT seq, kind, created_at, data FROM entries WHERE bot_id=? AND seq>? AND kind IN ('user','agent') ORDER BY seq`（不 `fetchall()`）。状态文件 `$CODYNC_HOME/diy/intake-state.json` 为 `{"version":1,"group_id":"...","last_seq":N,"updated_at":"...Z"}`（原子写入，0600；`diy` 目录 0700；仅当 `last_seq` 变化时写入）。缺失状态且未给 `--bootstrap-last-seq N`（N 为 >=0 整数）时 fail closed exit 2 且不写文件；`--bootstrap-last-seq` 会从 `seq>N` 开始扫描并在扫描后持久化状态（即使零行）；状态已存在时再给 `--bootstrap-last-seq` exit 2；状态 `group_id` 与解析群不一致 exit 2；状态/LATEST 损坏或不支持 schema exit 1，且在任何 archive 发布前完成预检。单写者锁 `$CODYNC_HOME/diy/intake-sync.lock`（0600；POSIX `fcntl.flock`，Windows `msvcrt.locking` 回退/重试；忙则受控 exit 2）覆盖状态读取、扫描、archive 发布、LATEST 更新与状态写入全过程并在所有路径释放。批次规则：每个已完成 agent（`final is True` 且非 `(pass)`）关闭当前人类批次；`from=host`、机器工具 nonce 前缀、malformed/non-dict 行被跳过；默认人类行 text 非字符串或不可 UTF-8 编码 fail closed exit 1 且不推进状态；非最终 agent 不关闭/重置批次也不越过开放批次推进水位；批次原始 `len(encoded)` 字节总和严格 `>1600` 才写文件（`<=1600` 跳过且不写文件，但仍按完成 agent 推进水位）。闭合批次 `>1600` 生成单条（`<UTC-date>-<seq>.md`，原始字节精确）或批次（`<UTC-date>-<first>-<last>.md`，带 seq 帧）只读 `0444` 文件；扫描末尾开放批次 `>1600` 立即归档并把水位推进到最大已扫描 seq；末尾开放批次 `<=1600` 保持水位在最近闭合边界/原 `last_seq`（不越过，以便下次合并后续消息直到超过阈值或闭合）；无批次时水位推进到最大已扫描 seq（含仅非最终 agent 行）。`$CODYNC_HOME/shared/inbox/LATEST.json`（inbox 0700，文件 0600）形状为 `{"version":1,"updated_at":"...Z","archives":[...]}`，每项含 `seq`（首条 human seq）、`first_seq`、`last_seq`（末条 human seq）、`created_at`（首条 human UTC ISO `...Z`）、`bytes`、`sha256`、`path`（绝对路径）、`preview`（首条原始人类文本第一行 strip 后最多 80 字符，不是帧注释）；按 `path` 去重，按 `(last_seq, first_seq, path)` 升序排序并保留最新 50 条；无变化的 archive 列表不重写 `updated_at`/文件。输出每归档一行 `codync-diy intake sync: archive status=saved|unchanged path="<json abs path>" sha256=<hex> seq=<first[-last]> bytes=<n>`（不打印 preview/正文），最后一行 `codync-diy intake sync: status=ok scanned=<n> archived=<n> skipped=<n> last_seq=<n>`（`skipped` 为 `<=1600` 被跳过的批次计数；无变化仍 status=ok）。archive 发布后若后续失败则不推进状态，重跑会以 `unchanged` 重新发布并合并 LATEST。通用 systemd 模板位于 `ops/systemd/codync-diy-intake.service`（oneshot，无网络/API）与 `ops/systemd/codync-diy-intake.timer`（`OnBootSec=30s`、`OnUnitActiveSec=20s`、`AccuracySec=5s`、`WantedBy=timers.target`）。`--dry-run` 复用完全相同的 home/group/state/LATEST/bootstrap 校验与 DB 扫描语义，但严格只读：不创建任何目录（含 `diy/inbox`）、不获取锁文件、不写/改 state 或 LATEST、不发布归档，也不修改任何权限或 mtime；逐批打印 `codync-diy intake sync: dry-run would_archive status=saved|unchanged path="<json abs path>" sha256=<hex> seq=<...> bytes=<n>` 或 `codync-diy intake sync: dry-run would_skip seq=<...> bytes=<n>`，末行 `codync-diy intake sync: status=dry-run scanned=<n> would_archive=<n> skipped=<n> last_seq=<n>`，返回 0；对无效参数、缺失 state/bootstrap、符号链接、坏 JSON 等仍与真实 sync 一样 fail closed。
- `init` 创建 `$CODYNC_HOME` 下的 profile/manifests/blackboard/bpc.manage/state 目录并写入示例 profile（0600），不再创建 `outreach` 目录；`status` 展示投影状态摘要并显示 `outreach=retired`（兼容旧状态形状）；`run` 透传参数给 `bpc.manage`；`rollback` 透传快照回滚；`gc` 清理旧 `snapshot-*.json`（拒绝在公开仓内执行）。
- `collab run` 细节：先解析仓库 git common dir 并在 `<git-common-dir>/codync-collab.lock` 获取非阻塞独占锁（忙则 preflight 失败退出 2，不创建任务也不启动 worker；锁持有至运行、合回、恢复与报告写入完成并覆盖所有错误路径），再校验 Spec、team profile、干净 git 工作树（`HEAD` 必须等于 `spec.workspace.base_commit` 且非 detached）与 `claude` 可执行文件，全部通过后才创建黑板任务；以真实 `claude` CLI 驱动 developer 与并行 lens（支持 `VERDICT_ONLY` 与 `DIRECT_PATCH`），`DONE` 后显式 checkout 目标分支并调用 `merge_patch_back`（ff-only），checkout 或合回失败时同样清理未提交产物并恢复干净的目标分支与工作树，同时保留已提交的审计分支；stdout 输出单行 JSON，同时写入 `$CODYNC_HOME/blackboard/tasks/<task_id>/terminal_report.json`；退出码 `0` 表示 DONE 且已合回，`1` 表示 `BLOCKED_FOR_HUMAN`/`MERGE_FAILED`/`ERROR`，`2` 表示 preflight 或用法错误。
- `DIRECT_PATCH` 低风险契约：`DIRECT_PATCH` lens 的 `allowed_patch_globs` 仅允许 `README.md` 与 `docs/**`；`LensRunner` 将全部 DIRECT_PATCH lens allowed globs 的并集写入每个 lens payload/`lens.json`/`state.lens` 的 `direct_patch_globs`，VERDICT_ONLY prompt 声明这些路径归并行 DIRECT_PATCH lens 所有、本身不构成 verdict-blocking defect（仅提示性抑制，模型仍可能 BLOCK，空补丁也可能遗留文档缺陷）。后端仅在所有 lens 通过后应用 direct patch；同一轮机械 re-gate 即为终态，不会对修订后的最终产物再跑第二轮 VERDICT_ONLY。
- `check-live` 与 `apply` 默认校验所有 `deleted=0` 的活跃群聊镜像行与主 bot 配置一致（忽略宿主侧镜像字段；Codync 2.66.1 休眠群镜像可能滞后的 `agentMessaging`/`cacheWarming`/`idleCompaction`/`limits` 也按宿主持久行为忽略，其余字段漂移仍 fail closed）；脏镜像会阻止 `apply` 在发送任何 `updateBot` 前失败。主 bot 已 apply 后若仅群镜像 `description` 漂移，可用 `bpc.manage repair-mirrors --apply` 逐镜像写回滚快照并修复；非描述字段漂移会 fail closed。
- `--profile`、`--manifests-dir`、`--local-root`、`--builtin-root`、`--codync-home` 可用于 `sync`、`check`、`doctor`，`init` 也接受 `--profile`/`--manifests-dir`/`--codync-home`；`intake save` 接受 `--group`/`--seq`/`--out`/`--codync-home`/`--profile`；`intake sync` 接受 `--bootstrap-last-seq`/`--dry-run`/`--codync-home`/`--profile`；`sync` 与 `check` 另接受 `--require-blackboard`；`doctor` 另接受 `--audit-io`、`--hours N` 与 `--strict-wt`（默认 wt.manage 外部项目 findings 为 advisory，`--strict-wt` 恢复严格阻断）。

### 治理模式、通道契约与主群命令边界

- `governance.mode` 由共享 `core/profile.py` 的 `governance_mode(profile)` 从 lead 存在性派生，不接受直接配置：存在唯一 lead（旧 `lead` 槽位或 `members[*].governance_role=="lead"`，同键去重；多个/冲突 lead 拒绝）为 `mbe_with_lead`，否则为 `single_admin`。运行态 profile 只看 `governance.lead`，不信任存储的 mode 字段；完整运行时校验写入 `governance.mode`，非 blackboard 局部校验返回 `governance: {mode: ...}` 且不要求 blackboard 块，既有运行态 spoof-return 路径保持不变。
- `bpc.manage` 用同一 helper 填充 `governance.mode` 与 `governance.admin_scope` / `lead_scope` / `worker_scope` / `lens_scope` 并注入四套公开角色模板：`mbe_with_lead` 下 admin 退出日常热路径、只在 4 类显式例外介入，lead 负责日常分发、独立验证协调与原群例行收尾；`single_admin` 下 admin 为默认 commander，worker/lens 向 admin 汇报。模板已升级到 Codync 2.66.1 原生协作契约，稳定 rule id 包括 `<role>.governance`、`governance.closeout`（群来源任务必须在原群公开收尾，禁止仅靠 `private chat` 关闭）、`governance.send_message`（请求/委派其他 bot 必须调用原生 `send_message`，载荷 <=500 字符含 task_id/goal/worktree path/SHA，禁止依赖文本 @ 提及）、`governance.collab`（多角色编码/审阅使用 `codync-diy wt open` + `collab run` 于原生 `add_task` thread 内，报告带 artifact path/SHA 或原生 `publish_artifact`）、`governance.last_tagged`（多标签群轮次中最后被 tag 的成员须综合先前成员答案给出简洁结论）、`governance.worktree`（Codync 代码任务用 `codync-diy wt open --project P --bot B --task T` / `wt close --project P --bot B --task T`，禁止触碰主检出、克隆到 `/tmp` 或运行 `am worktree create`）与 `governance.main_chat`（重构建/测试或写生产代码须用后台 `add_task`，禁止在主群执行 >15 秒命令或改代码；`git status`/`ls` 等短只读事实允许；群消息 >500 字符或 >1600 UTF-8 字节时须先存文件并只发 <=400 字符摘要、绝对路径与 sha256）；lead 模板另含 `lead.intake` 规则（读取 `shared/inbox/LATEST.json`）；四套模板的 `governance.main_chat` 还必须保留精确句子 `Group msg >500 chars/>1600 UTF-8 bytes: save to file; post <=400-char summary + absolute path + sha256.`，本地 override `governance.main_chat` 时不得丢失该句子。该 `>15s` 边界是校准后的模板指令，不是运行时计时器；编译模板预算默认 `warn_chars=2000`、硬上限 3800，四套模板加一个 `org-index` 指针的字符数与 UTF-8 字节数均 <=2000。
- `schemas/team-profile.schema.json` 仅更新字段描述，不新增必填字段、私有名称或真实标识；公开仓只使用 Example/Acme 占位名称与合成 ID。`tests/test_codync_diy.py` 与 `bpc.manage` 单测覆盖两种治理模式、模板编译预算（默认 warn_chars=2000，硬上限 3800）、契约文案/规则 id、审计只读与隐私、sanitization 正反向用例。

## 旧接口兼容性

- `outreach` 已退役/归档（2026-12-30）：历史 Python 逻辑保持原样、不改写也不再 active 执行；不再 patch 或 reinstall 到生产，由 Codync 2.66.1 原生 `send_message` + `rounds` + `publish_artifact` 取代。根 installer 默认跳过 outreach 安装与 `codync_outreach` 注册，归档 outreach installer 直接调用硬要求 `CODYNC_ENABLE_RETIRED_OUTREACH=1`；`sync/check/doctor/init/status` 不读写 `outreach/group_policy.json`、不调用 outreach（`sync` record `{"retired": true}`，`status` 显示 `outreach=retired`）。
- `blackboard` 既有 v0.1.0/v3 任务（无 `collab/marker.json`/`control.json`）行为保持不变，受控任务启用 v0.4.0 广义协作层；仅新增可选只读模块 `core/team_bindings.py` 消费根投影的团队绑定。
- Team Profile 的唯一 Schema 位于仓库根共享层 `schemas/team-profile.schema.json`（`bpc.manage/v1`），示例在 `schemas/examples/`；`bpc.manage`、`blackboard` 与根入口共同消费这一份配置，不在扩展目录内复制第二套同名 Schema。仅用 `bpc.manage` 编译的 profile 可省略 `blackboard` 块；`blackboard` 运行时要求该块存在，并在加载时额外校验角色/成员标识唯一、lens bot 引用与 capability 模式一致，外部文件不能通过 `runtime_schema` 跳过校验。
- `bpc.manage` 保持 `bpc.manage/v1` Schema 标识与既有命令语义；新增 `validate-profile`、`install-on-demand`（可选安装注册表与 `--prune`）、`repair-mirrors`、`rollback` 与编译选项 `--install-root`/`--codync-home`/三态 `--strict-layers`/`--no-strict-layers`。旧 `admin`/`workers`/`lenses` 形状的 `team_profile.json` 继续通过校验与编译（见 `schemas/examples/team_profile.legacy.example.json`）；旧清单省略 `budget` 时默认值改为 `warn_chars=2000`、`max_chars=3800`。`manifest.company` 可选择活动公司或 `companies[]` 中已声明公司（未知公司 exit 1），`organization.*` 保持不变。保留四节模板支持 `rule_id` 行尾标记：核心反射同 id 允许本地替换 builtin（与 include 顺序无关），锁定红线只允许相同正文去重，输出剥离标记。存在保留节贡献时严格分层扫描默认开启（含扩展路径扫描、三标题+可选/必需 `On-Demand Pointers` 契约与全量非 resident 路径引用校验）。带 `on_demand` 的清单需先运行 `install-on-demand`，编译类命令校验已安装只读目标与 hash；启用注册表（显式 `--state-dir` 或显式 `--codync-home`/非空 `CODYNC_HOME`）时仅记录当前 root+target，`--prune` 只删除已拥有且未修改的孤儿文件；不启用注册表时保持旧离线行为。`apply` 现有调用与快照格式保持兼容，`rollback` 消费同一 `bpc.manage/rollback/v1` 快照，且支持群镜像快照。

## 环境与兼容

- 运行时：Linux + systemd `--user`，Python 3.12（仅标准库），已测试 `codync-host 2.66.1`（2026-12-30 live isolated-group verification；`2.64.3` 仅保留为 retired outreach 历史基线）；详见 `compatibility.json`。
- `outreach` 为归档历史代码（历史版本只读访问本地 SQLite 并调用 `127.0.0.1:19222` 本地 API），默认不安装、不运行；active 命令改用 Codync 2.66.1 原生协作能力与只读本地 doctor 检查。
- `blackboard` 不依赖宿主运行时，需要 Python 标准库与 Git；新增团队绑定加载器只读消费 `$CODYNC_HOME/blackboard/team_bindings.json`。
- `codync-diy collab run` 需要可用 `claude` CLI（可用 `COLLAB_CLAUDE_BIN` 或 `BENCH_CLAUDE_BIN` 覆盖，单 worker 超时默认 2400 秒，可用 `--timeout` 或 `COLLAB_CLAUDE_TIMEOUT` 覆盖）；外部 `claude` 子进程只接收严格白名单环境变量（基础运行时、locale/XDG、代理/CA、Windows 必要项与 `CLAUDE_*`/`ANTHROPIC_*` 认证命名空间），嵌套会话标记 `CLAUDECODE`、`CLAUDE_CODE_ENTRYPOINT`、`CLAUDE_CODE_SESSION_ID`、`CLAUDE_CODE_SSE_PORT` 及 `AWS_*`/`GITHUB_TOKEN`/`GH_TOKEN`/`OPENAI_API_KEY` 等无关/敏感变量不会透传；受信任的 `claude_worker.py` 进程由 `CLIAdapter` 启动，仍继承 runner 环境与 `BENCH_*`/`CODYNC_HOME`。`--permission-mode bypassPermissions` 仅用于受信任的内部 spec/bot 输入，不是 OS/容器隔离，禁止用于不可信外部仓库/输入。
- `wt.manage` 只依赖 Python 3.12 标准库、Git CLI 与可选 AM 可执行文件；`worktree_root` 与 `projects` 是 `team_profile.json` 的可选字段，默认根目录为 `~/worktrees`；租约账本为 `$CODYNC_HOME/diy/worktrees.json`（Schema `codync-diy/worktree-leases/v1`，0600）与 `worktrees.lock`（0600）；`wt list`、`wt doctor`、`wt gc`（默认 dry-run）严格只读，`wt open`/`wt close` 与 `wt gc --apply` 持锁执行；主仓必须干净且位于默认分支才允许创建或 close 刷新；AM 采用自适应引导（探测 `am attach --help`：v0.7.0+ 传 `--mode readonly|dev --actor --task-id`，v0.6.2 仅调用 `attach --local`，无 attach 时回退 `doctor`），attach 进程 rc0/1 的结构化非挂载警告（含内嵌 doctor `exit_code=1` notes）写入 `wt open` JSON `warnings`，挂载失败或畸形/rc2 报告回滚并清理本次创建的 worktree 与分支；close 优先 `am worktree check-close`（旧版回退 `am status` 专用解析器：校验 topology 每个 entry 路径及 `bare/prunable/clean/unlanded` 布尔字段，阻塞标志 exit 1、畸形 exit 2，再加本地默认分支 ahead/祖先检查），无 attach doctor 与 check-close 保持严格 `_am_check_json` 三值退出码校验；verify close 始终要求 detached 且 HEAD 等于租约 `base_sha`（否则 exit 1 并提示 `--abort`，AM v0.6.2 verify 仅 detached-only、不能强制 readonly，强制 readonly 需要 AM v0.7.0+）；`wt open --mode verify --ref <sha-or-ref>` 跳过 fetch（`fetch=skipped_ref`）并精确 detach；`wt close --abort` 清理脏 worktree 需显式 `--force`；本地 main 领先远端时返回 `skipped_local_ahead`（exit 0 且不改 main）；`am=required` 缺少 `.am/project.json` 时 fail closed（exit 2）。
- `comm.manage` 0.2.0 只依赖 Python 3.12 标准库：`hook run` 仅 `exit 2` 阻断，所有 `CommError`/未预期异常统一为单行脱敏 `exit 2`（无 traceback/异常正文）；Rule 3 handle 与 `add_task.folder` 仅轻量语法校验（不查磁盘），只有 Rule 1 `[file-fallback]` 验证普通文件+SHA-256 且不限 bot workspace；`thread:` 目标经 `core/host.py::resolve_thread_owner` 只读解析 `codync.db`（`mode=ro` + `PRAGMA query_only=ON`）后套用 MBE 角色路由/跨群规则，无法解析 fail closed；Rule 4 默认 `0/60/60/12`，`team_profile.json` 可选 `comm` 块覆盖、CLI flag 优先，统计的是通过 Hook 的调用数而非宿主入队；`hook install` 固化 `--codync-home` 并在修改既有 settings 前写 0600 备份，`hook uninstall` 仅移除 comm 条目并保留 AM/其他 hooks，只读 `hook status` 校验脚本/profile/manifests/home 并报告 `problems`；最小 block-count audit 追加 `$CODYNC_HOME/comm.manage/audit.log`（0600/0700，字段仅 `ts/caller/rule/blocked`，失败不影响决策）。
- `bpc.manage` 的 `validate-profile`/`validate`/`build`/`install-on-demand` 与离线 `diff`（`--against`/`--left`/`--right`）只依赖 Python 3.12 标准库；`check-live`/`diff --live`/`apply`/`rollback`/`repair-mirrors --apply` 只读访问 `$CODYNC_HOME/codync.db` 与 `$CODYNC_HOME/token`；`apply`/`rollback`/`repair-mirrors --apply` 仅通过宿主本地 `updateBot` API 下发，编译产物硬上限 3800 字符。
- 根入口 `codync-diy` 与共享 `core/` 只依赖 Python 3.12 标准库；路径解析使用 `os.path.realpath(..., strict=True)` 受控处理符号链接循环（兼容 Python 3.14 `Path.resolve()` 行为变化）；`sync`/`check`/`doctor`/`rollback` 的离线测试使用临时 `CODYNC_HOME`、临时 SQLite、模拟 HTTP 宿主，不触碰真实 Bot 配置、真实 `group_policy` 或凭据。
- `pyproject.toml` 声明包名 `codync-diy` 0.8.0、Python `>=3.12`、零第三方依赖，并注册 `codync-diy = tools.cli:main` 入口；wheel 以 package data 包含 `extensions/`、`schemas/` 与 `tools/sanitization.py`（排除 `__pycache__`/字节码）。公开仓 sanitization gate 由 `python3 tools/sanitization.py .` 执行，禁止内部名称/路径/凭据，覆盖新增内部名称模式且不误伤公开作者 handle `x1han`。
- 共享 lens 输出/缺陷结构校验位于根 `core/protocol.py`（由 blackboard 兼容 facade 复用）；self-review 退出码 `2` 验证同时要求完整 schema、`exit_code=2`、`lens-self-review` 标记与持久化输出 SHA256。

## 目录导航

- `extensions/outreach/` — outreach 归档历史扩展（RETIRED/ARCHIVED 2026-12-30；[README](extensions/outreach/README.md) / [USAGE](extensions/outreach/USAGE.md)）
- `extensions/blackboard/` — blackboard 扩展（[README](extensions/blackboard/README.md)）；共享 `core/profile.py`、`core/storage.py`、`core/protocol.py`
- `extensions/bpc.manage/` — bpc.manage 扩展（[README](extensions/bpc.manage/README.md) / [SPEC](extensions/bpc.manage/SPEC.md)）；共享 `core/profile.py`、`core/storage.py`、`core/host.py`
- `extensions/wt.manage/` — wt.manage 扩展（[README](extensions/wt.manage/README.md)）；`codync-diy wt` 子命令与只读 `wt doctor`；共享 `core/profile.py`、`core/storage.py`
- `extensions/comm.manage/` — comm.manage 扩展（[README](extensions/comm.manage/README.md) / [SPEC](extensions/comm.manage/SPEC.md)）；`codync-diy comm hook run|install|uninstall|status` 零转发 `PreToolUse` 拦截守卫；共享 `core/profile.py`、`core/storage.py`、`core/host.py`
- `core/` — 共享语义校验、存储/锁、宿主只读访问、协议 helper 与投影实现
- `tools/cli.py` — 统一 CLI 入口；`codync-diy`、`ops/codync-diy.py` — 可执行包装与兼容转发
- `pyproject.toml` — 包元数据与 `codync-diy` console script 入口
- `install-codync-diy.sh`、`ops/register-claude-mcp.py` — 统一安装与 Claude Code 注册
- `ops/systemd/` — 通用用户级 systemd 模板（`codync-diy-intake.service` / `codync-diy-intake.timer`，20 秒周期）
- `registry.json`、`compatibility.json` — 组件注册表与兼容矩阵
- `CHANGELOG.md`、`HISTORY.md` — 版本与历史记录

MIT License
