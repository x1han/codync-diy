# bpc.manage

**Status: Spec v1 / compiler 0.6.1 implemented** — 0.6.1 延续 0.6.0 在 0.5.0 基础上新增由 lead 存在性派生的 `governance.mode`（`mbe_with_lead` / `single_admin`）与五个 `governance.*` 注入变量；四套公共角色模板已升级到 Codync 2.66.1 原生协作契约：模式感知治理范围规则、原群公开收尾契约（`WHEN closing a group-origin task -> DO origin-group closeout; NEVER use private chat.`）、原生 `send_message` 规则（`governance.send_message`）、多角色协作规则（`governance.collab`）、多标签收尾规则（`governance.last_tagged`）、校准后的主群命令边界（`governance.main_chat`）与 Codync worktree 调度规则（`governance.worktree`），rule id 为 `<role>.governance`、`governance.closeout`、`governance.send_message`、`governance.collab`、`governance.last_tagged`、`governance.main_chat`、`governance.worktree`。四套模板的 `governance.main_chat` 包含规则句 `Group msg >500 chars/>1600 UTF-8 bytes: save to file; post <=400-char summary + absolute path + sha256.`；lead 模板另有 rule id `lead.intake` 的规则行 `WHEN human review >500 chars or >1600 UTF-8 bytes -> DO read shared/inbox/LATEST.json; post <=400-char summary + absolute path + sha256.`；本地 override `governance.main_chat` 时必须保留该规则句。`team_profile.json` 是仓库根共享层 `schemas/team-profile.schema.json` 定义的唯一 `bpc.manage/v1` 配置，由 `bpc.manage`、`blackboard`（通过其中的 `blackboard` 块）与根入口 `codync-diy sync/check` 共同消费：`bpc.manage` 负责编译、`on_demand` 安装、部署/回滚与漂移检查，根入口负责把同一份 `team_profile.json` 投影到 `blackboard`（legacy `outreach` 投影已退役并跳过）。与根入口共享仓库根 `core/profile.py`、`core/storage.py`、`core/host.py`（语义校验、Python 3.14 安全的路径解析/原子写入、宿主只读访问与活跃群镜像校验）。

本 README 面向维护 Codync bot 常驻指令的管理员与扩展开发者，用于了解 `bpc.manage` 的定位、输入模型、设计原则、目录结构与命令用法。

`bpc.manage` 是 Codync 的**常驻指令与规则编译器**：把组织配置 `team_profile.json`、每个 bot 的清单（manifest）与 md 片段，编译成每个 bot 的常驻指令，并通过宿主 `updateBot` 下发。它直接放在 `extensions/bpc.manage/`，与 [`blackboard`](../blackboard/README.md) 等扩展并列（[`outreach`](../outreach/README.md) 已退役归档，不再是 active 依赖路径）。

## 物理分离与公开仓边界

- 工具与私人内容 100% 物理分离：公开仓只放规格、Schema、通用模板、占位符示例与编译器代码。
- 公开仓零私人信息：真实公司名、角色人名、内部路径、真实 bot id 与部署数据只存在于私人部署配置目录，永不提交。
- CI sanitization gate 用固定禁止词表扫描全仓；新增文件仍不得出现内部名称、公司名、角色人名、内部路径或真实 bot id，词表未覆盖的内容依赖人工评审。
- 编译器拒绝把 `build --out`、回滚状态目录、`on_demand` 安装根目录写入公开仓目录树；编译产物、回滚快照与安装的只读文档均只写到公开仓之外的本地/私人目录。
- `team_profile.json` 的 Schema 保持 `bpc.manage/v1`（加法升级、向后兼容）：既支持新增的 `organization` / `companies` / `members` 两级组织模型，也继续接受旧的 `admin` / `workers` / `lenses` 形状（见 `schemas/examples/team_profile.legacy.example.json`）。

## 当前策略

- **三层模型**：Layer 1 公开角色模板只放通用原型与变量；Layer 2 manifest + 编译器负责合并、校验、预算、重复行检测与 `--strict-layers`；Layer 3 公司/组织专属文档放在公开仓之外的 `local:` 文档，经 `on_demand` 只读安装到 bot 工作区。
- **四节公共模板**：`templates/roles/{admin,lead,worker,lens}.md` 各只有三个保留节 `identity`（`locked: true`，`# Identity`）、`core-reflexes`（`locked: false`，`# Core Reflexes (WHEN -> DO)`）、`hard-prohibitions`（`locked: true`，`# Hard Prohibitions (NEVER)`）；编译器按固定顺序合并并在有 resident 指针时生成 `# On-Demand Pointers`。编译目标为 2000 字符以内（四套模板含一个 `org-index` 指针均满足 `warn_chars=2000` 预算）。`lens.md` 的 worktree 规则另追加只读复验提示 `Read-only review: --mode verify --ref <sha>.`，`admin`/`lead`/`worker` 模板保持同一规则集。
- **精简编译内联**：四节模板建议常驻约 1000–2000 字符；默认 `warn_chars = 2000`、`max_chars = 3800` 硬上限，为宿主 `updateBot` 的 4000 字符限制留余量；编译同时输出字符数与估算 token（`ceil(chars / 4)`）。旧配置省略 `budget` 时同样采用 2000/3800。
- **深层按需指针与 resident**：深层流程/清单放到 `on_demand` 的 md 文档，安装到 bot 可读的只读标准路径 `<install-root>/bpc.manage/on_demand/<id>.md`（权限 0444），由触发词按需加载；编译产物中的指针打印真实可读路径，不再输出 `local:` / `builtin:` 符号引用。`resident` 默认 `true` 生成指针；`resident: false` 的文档仍安装并校验 hash/权限但不进编译指针；每个非 resident 条目的安装路径必须作为边界分隔的完整路径 token 出现在编译文本或任意 resident `on_demand` 源文档中（否则 exit 1）。
- **重复规则行检测**：每次编译扫描最终输出非标题/非代码块内容行，按列表标记、空白、大小写与末尾标点归一化；任意重复（含跨节与生成指针）exit 1。
- **严格分层扫描（默认自动）**：`compile_project(strict_layers=None)` 在存在任意保留节贡献时自动启用，纯旧片段默认关闭；`--strict-layers` 强制开启、`--no-strict-layers` 强制关闭（互斥），可用于 `validate` / `build` / `install-on-demand` / `diff`（编译模式）/ `check-live` / `apply` / `repair-mirrors`。动态收集 profile/manifest/Layer3 stem 术语与固定私人路径（`/home/`、`/Users/`、`/root/`、`/opt/`、`/srv/`、盘符、UNC、波浪线路径，避免误伤 URL 与 `~1000`）/退役工具 id，只扫描 resident 片段、旧 policy、resident on_demand 编译元数据。标题契约为按序 `# Identity`、`# Core Reflexes (WHEN -> DO)`、`# Hard Prohibitions (NEVER)` 且正文非空；存在 resident 指针时还必须追加非空的 `# On-Demand Pointers`，无 resident 指针时可省略，不得有额外 H1。
- **对齐两级组织模型**：`team_profile.json` 支持可选 `organization`、`companies[]`（单公司向后兼容）、`members` 映射；成员的 `governance_role` 取 `admin` / `lead` / `member`，`capabilities` 为多选标签（`worker:*` / `lens:*`）。模板按治理角色与能力标签自动选择。
- **治理模式派生**：`governance_mode(profile)` 只看 lead 是否存在（旧 `lead` 槽位或 `members[*].governance_role == "lead"`；运行态只看 `governance.lead`），不信任存储的 mode 字段；多个/冲突 lead 拒绝。模板注入 `{{governance.mode}}`（`mbe_with_lead` / `single_admin`）与 `{{governance.admin_scope}}` / `{{governance.lead_scope}}` / `{{governance.worker_scope}}` / `{{governance.lens_scope}}`。`mbe_with_lead` 下 admin 退出日常热路径、仅在 4 类显式例外介入，lead 负责日常分发、独立验证协调与原群例行收尾；`single_admin` 下 admin 为默认 commander。公开收尾契约与主群 `>15s`/写代码命令边界是校准后的模板规则，不信任运行时计时。
- **2.66.1 原生协作契约**：四套模板均嵌入稳定 rule id：`governance.closeout`（`WHEN closing a group-origin task -> DO origin-group closeout; NEVER use private chat.`）、`governance.send_message`（`WHEN requesting or delegating to another bot -> DO call native send_message with concise structured payload (<=500 chars: task_id, goal, worktree path/SHA); NEVER rely on @-mention in text (wakes nobody; counts as stray_mention).`）、`governance.collab`（`WHEN executing multi-role coding/review work -> DO run codync-diy wt open + collab run inside native add_task thread; report concise result with artifact path/SHA (or native publish_artifact).`）、`governance.last_tagged`（`WHEN acting as the last-tagged member in a multi-tagged group round -> DO synthesize prior members' answers into one concise conclusion.`）、`governance.main_chat` 与 `governance.worktree`。`governance.main_chat` 使用规则句 `WHEN heavy builds/tests/code edits -> DO background add_task; NEVER mutate code or run >15s in main chat; read-only facts ok. Group msg >500 chars/>1600 UTF-8 bytes: save to file; post <=400-char summary + absolute path + sha256.`；`governance.worktree` 必须包含精确句子 `WHEN coding -> DO codync-diy wt open/close --project P --bot B --task T; NEVER use main checkout, /tmp, or am worktree create.`；lead 模板另有 `lead.intake` 规则行 `WHEN human review >500 chars or >1600 UTF-8 bytes -> DO read shared/inbox/LATEST.json; post <=400-char summary + absolute path + sha256.`。本地 override `governance.main_chat` 时必须保留该规则句，避免丢失 >15s 与 >500 chars/>1600 字节边界契约；四套模板加一个 `org-index` 指针编译后仍保持字符数与 UTF-8 字节数 `<=2000` 且 `budget=ok`。
- **旧格式策略替换（仅旧片段）**：manifest 的 `policy` 仅保留用于旧式片段的 `hard-red-lines` 节替换（例如 `local:shared/policy.md`），且该片段整体锁定、只能整片段引用；与保留四节模板混用一律 exit 1，新 manifest 省略 `policy`。
- **只走 updateBot**：`apply`、`rollback` 与 `repair-mirrors` 仅调用宿主公开 `POST /api/updateBot`；严禁绕过 `updateBot` 调用私有 API，也不直接写宿主 SQLite。`check-live` 与 `apply` 默认校验全部 `deleted=0` 的活跃群聊镜像行与主 bot 配置一致（忽略宿主侧镜像专用字段），镜像漂移会在发送任何请求前阻止 `apply`，写入后仍漂移则返回带回滚快照路径的失败（exit 1，提示主记录已写入、仅镜像漂移，可运行 `repair-mirrors` 或 `rollback`）；成功输出包含 `mirrors=N`。`repair-mirrors` 在主 bot 描述已与编译结果一致的前提下，只修复活跃镜像的 `description` 漂移，先为每个镜像写回滚快照；非描述字段漂移、主 bot 未同步、畸形镜像与 HTTP/回读失败均 fail closed。
- **删掉重复操作手册**：工具参数以宿主 MCP Tool Schema 为唯一来源，常驻模板不重复 Tool Schema。

## 6 项设计原则

1. **显式交互模式分级**：默认 X-as-a-Service 约 80%、限时 Collaboration 约 15%、Facilitating 约 5%；在角色条目、清单与模板里显式声明默认模式与占比。
2. **极简清单 + 渐进式披露**：常驻内容只留清单式触发词与真实可读指针；深层内容按需加载；不与 Tool Schema 重复。
3. **独立质疑与外部判据**：按外部标准与证据验收，不靠自评；lens 独立质疑，区分观察、推断与建议。
4. **人格与执行信任域分离**：模板只承载身份、角色反射与通用 NEVER；硬红线由已配置的扩展代码拦截，prompt 文本不是安全边界。
5. **公开层与本地组织层物理分离**：公开模板只放通用原型；公司/组织规则、人名与私人路径放 Layer3 `on_demand` 文档，`--strict-layers` 负责兜底拦截泄漏。
6. **降低额外认知负荷**：使用单一 `team_profile.json` 作为共享输入；变量白名单自动注入、未知变量 fail closed；`locked: true` 红线锁定；层级、预算与退出码确定可预期。

## 目录

| 路径 | 内容 |
|---|---|
| [`SPEC.md`](SPEC.md) | 规范正文：变量注入、红线锁定、预算、命令与退出码语义 |
| [`scripts/bpc_manage.py`](scripts/bpc_manage.py) | 纯标准库编译器入口（`validate-profile` / `validate` / `build` / `install-on-demand` / `diff` / `check-live` / `apply` / `rollback` / `repair-mirrors`） |
| [`schema/manifest.schema.json`](schema/manifest.schema.json) | 每个 bot 的清单极简 Schema（`bpc.manage/v1`） |
| [`../../schemas/team-profile.schema.json`](../../schemas/team-profile.schema.json) | 仓库根共享的 `team_profile.json` 唯一 Schema（`bpc.manage/v1`，兼容新旧形状，含可选 `blackboard` 协作块，由 `bpc.manage`/`blackboard`/根投影共同消费） |
| [`templates/roles/`](templates/roles/) | 4 套四节通用脱敏角色模板：`admin.md` / `lead.md` / `worker.md` / `lens.md`（保留节 `identity` / `core-reflexes` / `hard-prohibitions`，第四节省 `on-demand-pointers` 由编译器生成） |
| [`../../schemas/examples/team_profile.example.json`](../../schemas/examples/team_profile.example.json) | 仓库根共享的新两级组织配置占位符示例（`organization` / `companies` / `members` / `blackboard`；兼容保留的 `outreach` 块已退役且根入口不再投影） |
| [`../../schemas/examples/team_profile.legacy.example.json`](../../schemas/examples/team_profile.legacy.example.json) | 仓库根共享的旧 `admin` / `workers` / `lenses` 形状向后兼容示例 |
| [`examples/manifest.example.json`](examples/manifest.example.json) | 每个 bot 的清单占位符示例（`role: "member"`、`on_demand`、`warn_chars=2000`；新 manifest 不再声明 `policy`） |
| [`examples/on_demand/`](examples/on_demand/) | 占位符 `on_demand` 深层文档示例 |
| [`examples/shared/policy.md`](examples/shared/policy.md) | **仅旧格式**占位符锁定中文硬红线片段示例（展示旧 `policy` 替换路径） |
| [`tests/test_bpc_manage.py`](tests/test_bpc_manage.py) | 离线单测（纯标准库，使用本地假 HTTP 宿主与临时 SQLite） |
| [`tests/mutation-bpc-manage.py`](tests/mutation-bpc-manage.py) | 变异测试脚本（每个种子故障都必须让对应测试失败） |

## 命令用法

所有命令只依赖 Python 3.12 标准库。`--local-root` 默认为 manifest 文件所在目录（私人部署配置目录），`--builtin-root` 默认为 `extensions/bpc.manage/`。

```bash
# 仅校验 team_profile.json
python3 extensions/bpc.manage/scripts/bpc_manage.py validate-profile \
  --profile team_profile.json

# 安装 on_demand 文档到 bot 可读的只读标准路径（默认预演/实际安装）
python3 extensions/bpc.manage/scripts/bpc_manage.py install-on-demand --dry-run \
  --profile team_profile.json --manifest manifest.json --local-root deploy-config \
  --install-root "$CODYNC_HOME/bots/<bot-id>/workspace"
python3 extensions/bpc.manage/scripts/bpc_manage.py install-on-demand \
  --profile team_profile.json --manifest manifest.json --local-root deploy-config \
  --install-root "$CODYNC_HOME/bots/<bot-id>/workspace"

# 启用安装注册表并安全清理本 root+target 的已拥有孤儿文档（先预演）
python3 extensions/bpc.manage/scripts/bpc_manage.py install-on-demand --prune --dry-run \
  --profile team_profile.json --manifest manifest.json --local-root deploy-config \
  --state-dir /path/outside/repo/bpc-manage-state
python3 extensions/bpc.manage/scripts/bpc_manage.py install-on-demand --prune \
  --profile team_profile.json --manifest manifest.json --local-root deploy-config \
  --state-dir /path/outside/repo/bpc-manage-state

# 静态校验（不写、不联网；校验安装目标存在、可读、只读且 hash 一致）
python3 extensions/bpc.manage/scripts/bpc_manage.py validate \
  --profile team_profile.json --manifest manifest.json --local-root deploy-config

# 保留节模板默认自动启用严格分层扫描；可显式强制开启/关闭
python3 extensions/bpc.manage/scripts/bpc_manage.py validate --strict-layers \
  --profile team_profile.json --manifest manifest.json --local-root deploy-config
python3 extensions/bpc.manage/scripts/bpc_manage.py validate --no-strict-layers \
  --profile team_profile.json --manifest manifest.json --local-root deploy-config

# 确定性编译到本地产物（原子写入；失败不写也不覆盖）
python3 extensions/bpc.manage/scripts/bpc_manage.py build \
  --profile team_profile.json --manifest manifest.json --local-root deploy-config \
  --out /path/outside/repo/compiled-worker.md

# 编译结果与本地快照/线上 Bot/两份文件对比
python3 extensions/bpc.manage/scripts/bpc_manage.py diff \
  --profile team_profile.json --manifest manifest.json --against snapshot.md
python3 extensions/bpc.manage/scripts/bpc_manage.py diff --live \
  --profile team_profile.json --manifest manifest.json
python3 extensions/bpc.manage/scripts/bpc_manage.py diff --left a.md --right b.md

# 只读漂移检查（读 $CODYNC_HOME/codync.db 与 $CODYNC_HOME/token）
python3 extensions/bpc.manage/scripts/bpc_manage.py check-live \
  --profile team_profile.json --manifest manifest.json

# 校验、保存本地回滚快照、仅经宿主 updateBot 下发、读回校验 hash
python3 extensions/bpc.manage/scripts/bpc_manage.py apply --dry-run \
  --profile team_profile.json --manifest manifest.json
python3 extensions/bpc.manage/scripts/bpc_manage.py apply \
  --profile team_profile.json --manifest manifest.json \
  --state-dir /path/outside/repo/bpc-manage-state

# 从 bpc.manage/rollback/v1 快照回滚（先写新快照，再仅经 updateBot 恢复并读回校验）
python3 extensions/bpc.manage/scripts/bpc_manage.py rollback --dry-run \
  --snapshot /path/outside/repo/bpc-manage-state/<snapshot>.json
python3 extensions/bpc.manage/scripts/bpc_manage.py rollback \
  --snapshot /path/outside/repo/bpc-manage-state/<snapshot>.json \
  --state-dir /path/outside/repo/bpc-manage-state

# 主 bot 已 apply 后，修复活跃群镜像的 description 漂移（默认预演）
python3 extensions/bpc.manage/scripts/bpc_manage.py repair-mirrors \
  --profile team_profile.json --manifest manifest.json --local-root deploy-config
python3 extensions/bpc.manage/scripts/bpc_manage.py repair-mirrors --apply \
  --profile team_profile.json --manifest manifest.json --local-root deploy-config \
  --state-dir /path/outside/repo/bpc-manage-state
```

### `on_demand` 安装根目录解析顺序

1. `--install-root` 显式参数；
2. manifest 的 `on_demand_install_root`（相对路径按 `--local-root` 解析）；
3. 宿主数据库 `$CODYNC_HOME/codync.db` 中匹配 `deploy.target` 的 bot 的 `config.cwd`；
4. `$CODYNC_HOME/bots/<bot-id>/workspace`。

无法确定安装根、宿主数据库缺失或目标不可解析时返回 exit 2。安装根必须位于公开仓目录树之外（否则 exit 2）。`on_demand` 文档安装到 `<install-root>/bpc.manage/on_demand/<id>.md`，写入为原子写入 + 权限 `0444`；同一 manifest 的 `on_demand` id 不可重复（exit 1）。安装/校验拒绝任一符号链接组件、逃逸安装根或符号链接循环（exit 2）。`install-on-demand` 编译后只做安装和状态汇报；`validate` / `build` / `diff --against` / `diff --live` / `check-live` / `apply` 都会校验已安装目标存在、为普通可读文件、只读且内容 SHA-256 与源文档一致：缺失/可写/hash 漂移 exit 1，符号链接/不可读 exit 2。`resident` 默认 `true`，只有 resident 条目生成编译指针；`resident: false` 的文档仍完整安装与校验但不编译进指针节，且每个非 resident 条目的解析后安装路径必须作为边界分隔的完整路径 token 出现在编译文本或任意 resident `on_demand` 源文档中（否则 exit 1，错误信息给出条目 id 与路径）。编译产物中的 `# On-Demand Pointers` 只为 resident 条目输出 `- {id}: WHEN {triggers} -> Read {真实安装路径}{ - summary}`，不含 `local:` 或 `builtin:` 符号引用；无 resident 条目不生成该节。

### `rollback` 语义

- 只接受现有 `bpc.manage/rollback/v1` 快照，读取 `target`、`bot_id`、`previous_description`、`previous_sha256`（以及可选 `previous_chars` 一致性校验）。镜像快照（`bot_id` 为真实群镜像行）可正常回滚：`resolve_live_bot_by_id` 接受 `kind=agent`、`threadOf` 指向主 bot 且非 `group`/`hidden` 的活跃镜像行，同时仍拒绝真正的群行与隐藏行。
- 快照缺失/不可读/非 UTF-8 exit 2；JSON 非法、schema 不符、必需字段缺失或类型错误、`previous_sha256`/`previous_chars` 与 `previous_description` 不一致 exit 1。
- 通过宿主数据库只读解析 `bot_id` 当前描述；当前描述已等于快照 `previous_description` 时返回 0 且不发请求、不写新快照。
- `--dry-run` 只校验并展示当前/恢复 hash 与字符数，不发请求、不写新快照。
- 实际写入前先在状态目录（默认 `$CODYNC_HOME/bpc.manage/state`，可用 `--state-dir` 覆盖）原子写入一份新的 `bpc.manage/rollback/v1` 快照（记录当前描述，便于再次回滚），随后仅调用 `POST http://127.0.0.1:$CODYNC_PORT/api/updateBot`，再从宿主数据库回读校验 hash。
- `updateBot` 失败返回 exit 2 并提示新快照路径；回读不一致返回 exit 1 并提示新快照路径；不会部分写入宿主描述。输出不泄漏 token，错误中的 token 统一替换为 `[REDACTED]`。

### 其他命令要点

- `install-on-demand` 安装注册表：`--state-dir` 显式指定；否则仅当显式传入 `--codync-home` 或 `CODYNC_HOME` 环境变量非空时使用 `<codync-home>/bpc.manage/state`（空环境变量按未设置）；否则禁用注册表并保持旧离线行为，不创建真实 `~/.codync`。注册表为 `<state-dir>/on_demand-registry.json`（schema `bpc.manage/on_demand-registry/v1`，目录 `0700`/文件 `0600`，须在公开仓外且拒绝符号链接/非普通文件），结构为 `roots[<resolved install_root>][<deploy.target>] = {last_manifest_id, targets: {<entry_id>: {path, sha256}}}`。仅更新当前 root+target 桶，保留其他 root/target 桶（旧 target 桶不自动删除，需要人工清理）。执行顺序为读取/校验注册表 → 安装并校验全部当前条目 → 仅 `--prune` 时清理 → 最后写注册表；任一安装/校验失败不清理、不写注册表。`--prune` 必须能解析状态目录（否则 exit 2）；只删除已记录于当前 root+target、当前不再使用、未被同 root 其他 target 桶引用、严格位于 `<install_root>/bpc.manage/on_demand` 下且无符号链接/逃逸、普通文件、当前 SHA-256 等于记录值的文件；修改过的文件保留并报告 `skipped_modified`，未记录文件报告 `skipped_unowned` 并保留（需人工一次性清理），共享路径报告 `skipped_shared`。`--dry-run` 不写盘、不删除，零条目计划在 `--prune` 下仍加载注册表并清理。
- `validate-profile` 只校验 `team_profile.json`，输出 `validate-profile: ok profile_sha256=<sha>`。
- `build` 输出 `chars`、`estimated_tokens`（`ceil(chars / 4)`）、`bundle_sha256`（UTF-8 编译文本的 SHA-256）与 `budget`（`ok` / `warn`）。`chars` 是实际写入的编译文本字符数（含末尾单个 LF）。同输入同字节、同 hash。超过 `max_chars` 返回 exit 1 且不写产物；超过 `warn_chars`（默认 2000）仅告警并返回 0。随仓示例 `examples/manifest.example.json` 使用四节模板与示例 `on_demand` 指针，编译约 1600–1800 字符（视安装根路径长度而定），属 `budget=ok`。
- `diff`：一致返回 0；有差异返回 1（打印 unified diff 与增删行数摘要）；文件不可读或参数不合法返回 2。三种只读模式：`--against FILE` 对比编译结果与本地快照；`--live` 对比编译结果与线上 Bot；`--left FILE --right FILE` 对比任意两份文件。
- `check-live`：一致返回 0；漂移返回 1；无法判定（缺 token、数据库不可读、目标不存在/歧义/已删除等）返回 2。输出 `target`、`bot_id`、长度与 SHA-256（match 行含 `chars` 与 `sha256`；drift 行含 `expected_*` 与 `live_*`），不打印 token 或凭据。
- `repair-mirrors`：编译并解析线上目标（`resolve_live_target` 排除 `threadOf` 非空或 id 为 `groupchat-*` / `thread-room-*` 的群镜像行，按名称解析主 bot 时不会把镜像当候选）；要求主 bot 当前描述严格等于编译结果，否则 exit 1 并提示先运行 `apply` 或 `rollback`，不写任何内容。检查同一 bot 的全部活跃群镜像：畸形镜像 exit 2；存在 `description` 以外字段漂移 exit 1 且不写；无漂移返回 0 并输出 `already clean`。默认 dry-run 仅报告每个漂移镜像 id、字段与 `would_apply`，不写盘不发送。`--apply` 先为每个 description 漂移的活跃镜像（`deleted=0`）写入既有 `bpc.manage/rollback/v1` 快照（`bot_id` 为镜像 id，`previous_description` 为旧镜像描述，`next` 为编译文本），再逐一调用 `updateBot` 更新镜像，主 bot 不受影响；随后从数据库回读每个镜像并校验主 bot 描述未变、全部活跃镜像与期望一致；HTTP 失败 exit 2、回读/写后漂移 exit 1，错误信息含快照路径。
- `apply`：先执行完整校验与预算检查（硬上限 3800 字符）；目标与线上一致时返回 0 且不发请求。
- `apply --dry-run`：不发请求、不写快照，但仍需可读 token、合法 `CODYNC_PORT` 与可解析的线上目标（先解析线上状态才能判断是否一致或展示计划变更）。
- `apply` 实际写入前把 `previous_description` 与前后 hash 以临时文件 + `fsync` + `os.replace` 原子写入状态目录（文件权限 `0600`，默认 `$CODYNC_HOME/bpc.manage/state`，可用 `--state-dir` 覆盖），随后只调用 `POST http://127.0.0.1:$CODYNC_PORT/api/updateBot`（默认端口 19222，禁用环境代理与重定向），写后从宿主数据库回读校验 hash：不一致返回 1，数据库不可读/记录缺失/配置畸形返回 2（不回退信任 API 响应）。
- `--codync-home` 可在 `install-on-demand`、`validate`、`build`、`check-live`、`apply`、`rollback` 中覆盖 `$CODYNC_HOME`；宿主环境变量 `CODYNC_HOME`（默认 `~/.codync`）、`CODYNC_PORT`（默认 `19222`，取值 1–65535）。

### 退出码

| 退出码 | 含义 |
|---|---|
| `0` | 成功（允许 `warn_chars` 告警） |
| `1` | 确定性校验失败或冲突：Schema 不合法、未知/缺值变量、输入字符串含不可编码的 lone surrogate、缺少 front matter 必需 `id`、缺少角色绑定或 lead 未配置、占比之和不为 100、`warn_chars` 大于 `max_chars`、未声明 override 的重复地址、override 指向锁定目标/保留节/含保留节的整片段、悬空引用、`policy` 片段未锁定/引用节/与保留四节模板混用、`identity` 重复或未锁定、保留节空正文、声明编译器独占的 `on-demand-pointers` 节、重复归一化规则行、`--strict-layers` 命中禁止词或标题契约不符、`on_demand` id 重复、已安装 `on_demand` 目标缺失/可写/hash 漂移、org-index 路径未列出、超过 `max_chars`、`diff` 发现差异、`check-live` 漂移、`apply`/`rollback` 回读不一致、`rollback` 快照 schema/字段/hash 不合法 |
| `2` | 不可判定或用法/状态错误：front matter/节标记语法畸形、非法 `locked` 值、同片段重复节 id、冲突 override 声明、锁定元数据互相矛盾、路径解析失败（如 symlink loop）或 `on_demand` 安装根/目标含符号链接或逃逸/位于公开仓内、无法确定安装根、输出/状态目录不可写、无法读取输入文件或线上状态/宿主 token/数据库、宿主 API 失败、`rollback` 快照不可读/非 UTF-8、用法错误 |

### 实现补充约定（与 SPEC 一致）

- 每个片段必须带 front matter `id`；带 `role` 的片段必须与所选模板集合一致（例如 `worker` 清单不能包含 `lead.md` 模板；`member` 清单仅可包含其治理角色/能力允许的模板）。
- 片段元数据、变量来源值、`on_demand` 指针文本中出现 `{{` 或 `}}` 一律 fail closed（exit 1）。
- `includes` 越靠前层级越高；任何地址出现多个定义时，只要任一有效定义为 `locked: true` 即 exit 1；非锁定重复地址必须由匹配的 override 显式声明，否则 exit 1。
- `interaction_mode` 按字段逐级取值（`manifest` > 角色条目 > Schema 默认 `x-as-a-service` / `80/15/5`）；`mix` 的三个占比键也按键逐级覆盖，解析后的三档占比总和必须为 100（否则 exit 1）。
- override 内容替换目标地址在编译输出中的首次出现（重复定义的后续出现被抑制），不作为新地址加入地址空间；替换片段自身声明的地址不得与已包含地址（目标本身除外）或其他替换片段冲突，也不得重定义任何锁定 id，否则 exit 1。`target` 为整片段时，若该片段含任何锁定节则拒绝（exit 1），避免整片段替换删除锁定红线。
- 代码块（fenced code）内的 `#` 标题与节标记按正文处理，不参与节边界与元数据解析。
- `on_demand` 引用的文件在 `install-on-demand` 与编译类命令中读取并计算 SHA-256；缺失/不可读 exit 2，重复 id exit 1。`validate` 不再允许缺失深层文档。
- 路径解析失败（例如 symlink loop 的片段引用、`--local-root`、`--builtin-root`、`--out`、`--state-dir`、`--install-root`）按 exit 2 受控拒绝：打印 `bpc.manage: error:`，不打印 traceback、不写盘。
- JSON 输入字符串必须可编码为 UTF-8；lone surrogate（如 `\ud800`）在 `validate` 与 `build` 阶段一致以 exit 1 受控拒绝，不打印 traceback、不写产物。
- 退出码 1 或 2 时不写出编译产物、不回读部署、不覆盖已有产物。
- 角色条目与 manifest 的 `company`（可选字段）填写时必须与 `manifest.company` 一致，否则 exit 1；`manifest.company` 可等于活动公司或 `companies[]` 中已声明公司 id，未知公司 exit 1；选中公司的 `id` / `name` 注入 `{{company.id}}` / `{{company.name}}`，`organization.*` 仍来自 `organization`（或回退活动公司）。`governance_role` 必须为 `admin` / `lead` / `member`；`capabilities` 元素必须匹配 `^(worker|lens):[a-z0-9][a-z0-9_-]{0,47}$`（违例 exit 1）。`member` 清单必须能在 `members[manifest.id]` 找到条目；若 `governance_role` 为 `member`，至少有一个 `worker:*` 或 `lens:*` 能力标签才能选出模板。
- `policy` 仅用于旧格式片段：引用片段必须 `locked: true`、只能整片段引用（不能带 `#section`）、片段 `role`（如有）必须在允许模板集合内；命中后编译器跳过旧片段中 `hard-red-lines` 节并在原位置输出该锁定片段。若任一被包含片段贡献保留四节（`identity` / `core-reflexes` / `hard-prohibitions`），声明 `policy` 即 exit 1。
- 保留四节合并：`identity` 恰好 1 个且锁定贡献者；`core-reflexes` / `hard-prohibitions` 可按 include 顺序跨不同片段合并；每个贡献者正文非空；同一保留节地址重复仍 exit 1；override 不得指向保留节或含保留节的整片段。保留节 bullet 可带行尾 `<!-- bpc.manage:rule id=<slug> -->`（`^[a-z][a-z0-9._-]{1,63}$`）；其余位置/畸形标记/同一贡献重复 id exit 1。标记在合并时剥离：`core-reflexes` 同 id 归一化正文相同去重，不同正文仅允许 builtin+local（与 include 顺序无关，local 胜出），两个 builtin 或两个 local 冲突 exit 1；`hard-prohibitions` 锁定，同 id 只允许完全相同去重，任何正文差异 exit 1。合并先于重复规则行检测，输出不得含标记或重复 rule id。旧片段无标记保持原行为。
- 重复规则行：编译输出中非标题/非 fenced code 内容行归一化（去列表标记、折叠空白、去首尾空白与末尾 `。.;；,，`、casefold）后不得重复，包括跨节与生成指针。
- 严格分层扫描默认自动：存在任意保留节贡献时启用，纯旧片段默认关闭；`--strict-layers` / `--no-strict-layers` 互斥强制开关（`validate`/`build`/`install-on-demand`/`diff` 编译模式/`check-live`/`apply`/`repair-mirrors`）。只扫描 resident 被包含片段原始源、旧 `policy`、resident `on_demand` 的 `id`/`triggers`/`summary`；不扫描生成路径、非 resident 文档与其他 manifest 元数据。动态术语来自 profile 组织/公司/成员/旧槽位、manifest id/target、`local:orgs/` 文件 stem（排除 `index`/`org` 与通用治理键 `admin`/`lead`/`worker`/`lens`）；固定拦截路径子串 `/home/`、`/Users/`、`/root/`、`/opt/`、`/srv/`，盘符 `[A-Za-z]:\` / `[A-Za-z]:/`（字母数字边界，避免误伤 `http://`），UNC `\\server\share` / `//server/share`（URL 安全边界），波浪线 `~/` / `~\` / `~user/`（不误伤 `~1000`），以及退役工具 id `codync_outreach`/`speak_in_group`/`post_room_line`。标题契约：按序 `# Identity`、`# Core Reflexes (WHEN -> DO)`、`# Hard Prohibitions (NEVER)` 且正文非空；存在 resident 指针时还必须追加非空 `# On-Demand Pointers`，无 resident 指针时可省略，不得有额外 H1。
- 迁移：内置模板旧节 `identity-anchor`、`hard-red-lines`、`format-and-aesthetic-ruler` 已移除；针对它们的 override/policy 不适用于新四节模板。

## 测试与验证

```bash
python3 -m unittest discover -s extensions/bpc.manage/tests -v
python3 extensions/bpc.manage/tests/mutation-bpc-manage.py
```

单测全部离线运行：校验/编译/对比/`on_demand` 安装在临时目录进行；`check-live`、`apply` 与 `rollback` 使用临时 `CODYNC_HOME`、临时 SQLite 与本地 `127.0.0.1` 假 HTTP 宿主，不触碰任何真实线上 Bot 或真实凭据。

## 当前范围

已交付规格、Schema（含两级组织模型、多公司选择与旧形状兼容）、带 `rule_id` 与治理模式的角色模板（含 2.66.1 原生 `send_message` / `collab` / `last_tagged` / `closeout` 契约、`governance.main_chat` 群消息体量边界句子与 `lead.intake`）、占位符示例、纯标准库编译器 0.6.1（含治理模式/scope 变量、三态严格扫描、`install-on-demand` 注册表与 `--prune`、`repair-mirrors`、`rollback`）、离线单测与变异测试；不引入第三方运行时依赖；不改 `outreach` 归档代码与 `blackboard` 现有行为。`team_profile.json` 到 `blackboard` 的共享投影由仓库根入口 `codync-diy sync/check` 实现（见根 [README](../../README.md)；legacy `outreach` 投影已退役跳过）。
