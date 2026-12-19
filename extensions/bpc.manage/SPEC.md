# bpc.manage Spec v1

**Status: Spec v1 / compiler 0.2.0 implemented.** 本文件是 `bpc.manage` 常驻指令与规则编译器的规范；编译器入口为 `scripts/bpc_manage.py`，离线单测与变异测试位于 `tests/`。Schema 标识保持 `bpc.manage/v1`，团队配置为加法式升级、向后兼容。

## 1. 命名与范围

- 扩展名、目录名、文档标题统一为 `bpc.manage`；目录是 `extensions/bpc.manage/`，与 `extensions/outreach/`、`extensions/blackboard/` 并列。
- 文档 schema 标识统一为 `bpc.manage/v1`，出现在 `team_profile.json` 与每个 bot 的清单（manifest）的 `schema` 字段中。
- 工具与私人内容 100% 物理分离：公开仓库只放规格、Schema、通用脱敏模板与占位符示例；真实组织名、角色人名、私人路径、真实 bot id、部署数据只存在于公开仓库之外的私人部署配置目录，永不提交。
- 公开仓库受 CI sanitization gate 扫描；门禁使用固定禁止词表拦截已知内部名称，不能覆盖通用公司名、内部路径或真实 bot id，其余内容依赖人工评审。
- `team_profile.json` 由 `bpc.manage` 与根入口 `codync-diy sync/check` 共同消费；根入口把同一份配置投影到 `outreach` 与 `blackboard`，`bpc.manage` 不跨扩展 import。

## 2. 输入模型

`bpc.manage` 的输入是 `team_profile.json`，再加每个 bot 的清单和 md 片段。

1. **`team_profile.json`**（`schema/team_profile.schema.json`）：泛化组织配置。
   - `schema`：必需，固定为 `bpc.manage/v1`。
   - `company`：必需，`{ id, name }`（可选 `description` 备注，不注入指令），当前活动公司。
   - `organization`：可选，`{ id, name }`（可选 `description`）；缺省时 `organization.*` 变量回退到 `company`。
   - `companies`：可选非空数组，每项 `{ id, name }`（可选 `description`）；id 必须唯一，且必须包含与活动 `company` 的 id 与 name 完全一致的一项（两级组织模型）。
   - `members`：可选成员映射（键为 slug），每个成员必须带 `governance_role ∈ {admin, lead, member}`，可选多选 `capabilities` 标签数组（最多 32 个、不可重复，元素匹配 `^(worker|lens):[a-z0-9][a-z0-9_-]{0,47}$`），可选 `company`（必须属于已知公司集合）。成员条目仍包含 `name`、`title`、`identity_anchor`，可选 `interaction_mode` 与 `notes`。使用 `members` 时至少包含 1 个成员；旧的 `admin` / `workers` / `lenses` 字段仍可与 `members` 并存并各自接受校验。
   - 旧形状（无 `members`）：`admin`、`workers`、`lenses` 均必需；`admin` 若带 `governance_role` 必须为 `admin`，`workers`/`lenses` 条目若带 `governance_role` 必须为 `member`。旧形状示例见 `examples/team_profile.legacy.example.json`。
   - `lead`：可选单例；缺省时 `team_profile` 本身仍合法，但 `role: "lead"` 的清单在旧形状下失败，除非 `members` 中存在匹配的 `governance_role: "lead"` 成员。
   - `outreach`：可选 outreach 投影块，允许键为 `briefing_mode`（1–64 字符字符串）、`chief`（0–200 字符字符串）、`allow_cross_group_reach`（布尔）、`brief_quota_without_boss`（0–1000 整数）、`strict_workorder`（布尔）、`brief_template` / `closing_hint_template` / `closing_nudge_template`（1–4000 字符字符串）；由根入口投影到 `outreach/group_policy.json`。
   - 角色条目（含 `members` / `admin` / `lead` / `workers` / `lenses` 任一）允许键：必需 `name`、`title`、`identity_anchor`；可选 `interaction_mode`、`notes`、`governance_role`、`capabilities`、`company`。
2. **每个 bot 的清单**（`schema/manifest.schema.json`）：`schema`、`id`、`company`、`role`、`interaction_mode`、`includes`、`on_demand`、`on_demand_install_root`、`policy`、`overrides`、`budget`、`deploy`。
   - `role` 可取 `admin` / `lead` / `worker` / `lens` / `member`。
   - `includes`：`role: "member"` 时可为空数组并在无内置角色模板时自动前置默认模板；其他角色仍须非空。
   - `on_demand_install_root`：可选，1–1000 字符且不得含变量语法；用作 `on_demand` 安装根（相对 `--local-root` 解析）。
   - `policy`：可选片段引用（`builtin:`/`local:`，不能带 `#section`，不得含 `..` 或 `//`），指向替换内置英文硬红线的锁定片段。
   - `on_demand` 每项允许 `id`、`ref`、`triggers`（1–32 个非空唯一触发词）、可选 `summary`；`id` 在同一清单中不可重复，整项不可重复。
   - `budget` 默认 `warn_chars = 2600`、`max_chars = 3800`；`warn_chars` 不得大于 `max_chars`。
3. **md 片段与节**：角色模板或部署方片段，可带片段级 front matter 和节级锁定标记（见第 4、5 节）。

两份 Schema 均重复定义了 `slug` 与 `interactionMode` 两个 `$defs`，修改时须保持同步。

角色绑定规则（旧槽位优先，其次回退到 `members[manifest.id]`）：

| `manifest.role` | 选中的 `team_profile` 条目 | 缺失时行为 | 允许模板 / 默认模板 |
|---|---|---|---|
| `admin` | 有 `team_profile.admin` 用它；否则 `members[manifest.id]` 且 `governance_role=admin` | 两者都没有 exit 1 | `admin` / `admin` |
| `lead` | 有 `team_profile.lead` 用它；否则 `members[manifest.id]` 且 `governance_role=lead` | 两者都没有 exit 1（不合成替身） | `lead` / `lead` |
| `worker` | 有 `team_profile.workers[manifest.id]` 用它；否则 `members[manifest.id]` 且 `governance_role=member` 并带 `worker:*`；若 id 在 `lenses` 或不在 `members` 仍报缺绑定 | 缺失或能力不匹配 exit 1 | `worker` / `worker` |
| `lens` | 有 `team_profile.lenses[manifest.id]` 用它；否则 `members[manifest.id]` 且 `governance_role=member` 并带 `lens:*`；若 id 在 `workers` 或不在 `members` 仍报缺绑定 | 缺失或能力不匹配 exit 1 | `lens` / `lens` |
| `member` | 必须 `members[manifest.id]` | 缺失 exit 1 | `governance_role=admin`→`{admin}`；`lead`→`{lead}`；`member` 按能力：`worker:*` 加 `worker`，`lens:*` 加 `lens`；两者都有时默认 `worker`（可显式引用两套模板），两者都无 exit 1 |

- 若 `manifest.role == "member"` 且 `includes` 中没有任何内置角色模板（`builtin:templates/roles/*.md`），编译器自动在 `includes` 最前前置默认模板 `builtin:templates/roles/<default_template>.md`。
- 角色条目若带 `company`，必须属于 `team_profile` 的已知公司集合（`company.id` 及 `companies[].id`）；编译时还必须等于 `manifest.company`，否则 exit 1。
- `manifest.company` 必须等于 `team_profile.company.id`，且 `manifest.company` 必须通过 slug 校验，否则 exit 1。

## 3. 变量注入规范

### 3.1 语法与白名单

变量写成 `{{variable.path}}`（花括号内两侧允许空白）。只允许以下 14 个变量，均为纯文本替换：

| 变量 | 来源 | 说明 |
|---|---|---|
| `organization.id` | `team_profile.organization.id`，缺省回退 `company.id` | 组织标识键 |
| `organization.name` | `team_profile.organization.name`，缺省回退 `company.name` | 组织显示名 |
| `company.id` | `team_profile.company.id` | 活动公司标识键 |
| `company.name` | `team_profile.company.name` | 活动公司显示名 |
| `bot.id` | `manifest.id` | 当前 bot 清单键 |
| `bot.name` | 解析出的角色条目 `name` | bot 显示名 |
| `bot.governance_role` | 解析出的治理角色 | `admin` / `lead` / `member` |
| `bot.capabilities` | 角色条目 `capabilities` | 逗号加空格连接；无能力标签时为 `(none)` |
| `role.kind` | `manifest.role` | `admin` / `lead` / `worker` / `lens` / `member` |
| `role.title` | 角色条目 `title` | 角色头衔 |
| `role.key` | 单例/旧槽位为 `admin` / `lead`；`workers`/`lenses`/`members` 为 `manifest.id` | 角色映射键 |
| `identity.anchor` | 角色条目 `identity_anchor` | Identity Anchor 正文 |
| `interaction.mode` | 解析后的交互模式默认值 | 见 3.2 |
| `interaction.mix` | 解析后的三档占比 | 渲染为 `x-as-a-service 80% / collaboration 15% / facilitating 5%`（按实际数值） |

### 3.2 自动注入规则

- **Identity Anchor 自动注入**：角色模板的 `identity-anchor` 节标记为 `locked: true`，正文含固定文字与白名单变量占位符，不得写死身份值；当前模板正文还自动注入 `Governance role: {{bot.governance_role}}. Capabilities: {{bot.capabilities}}.`。编译器从 `team_profile.json` 对应角色条目自动注入 `{{bot.name}}`、`{{role.title}}`、`{{organization.name}}`、`{{company.name}}`、`{{identity.anchor}}` 等。清单与下层片段不得重写已锁定的 Identity Anchor 节。
- **交互模式自动注入**：按字段逐级取值，优先级 `manifest.interaction_mode` > 角色条目 `interaction_mode` > Schema 默认值。默认 `default = "x-as-a-service"`；默认占比 `x_as_a_service=80`、`collaboration=15`、`facilitating=5`。解析后的三档占比之和必须为 100，否则 exit 1。`{{interaction.mode}}` 注入默认模式名，`{{interaction.mix}}` 注入渲染后的占比字符串。
- 替换为**单遍扫描**：变量值写入后不再被当作模板二次展开；来源值中出现 `{{` 或 `}}` 时在校验阶段拒绝，exit 1。

### 3.3 缺失可选角色（如 `lead`）时的行为

- 旧形状下 `team_profile.lead` 缺失时 `team_profile.json` 仍然合法；`admin`、`workers`、`lenses` 不受影响。
- 编译器**不合成** lead 身份、不回退到 admin 或其他角色；只有 `members` 中存在匹配 `governance_role: "lead"` 的成员时，`role: "lead"` 清单才会经成员回退绑定成功。
- 任何 `role: "lead"` 的 manifest 无匹配条目时校验失败，exit 1，诊断说明可选角色 lead 未配置或缺少对应成员。
- 变量白名单不包含任何 `lead.*` 变量；出现此类引用按未知变量处理，fail closed exit 1。

### 3.4 未知变量与 Fail Closed

- 任何不在白名单中的变量、缺值/空值的必需来源变量、缺失花括号或不成对的 `{{` / `}}` 都使编译失败，返回 **exit 1**，诊断包含片段引用、行号与变量名。
- 禁止回退为空字符串，禁止读取环境变量或主目录做隐式展开，禁止自动创建缺失字段。
- 变量扫描覆盖被包含片段的正文（含代码块）；片段元数据中也不得出现变量语法。
- 变量错误时不写出任何编译产物（原子失败）。
- 所有 JSON 输入字符串必须可编码为 UTF-8；JSON 转义产生的 lone surrogate（如 `\ud800`）在校验阶段按确定性错误拒绝，返回 **exit 1**，不写产物。

## 4. md 片段与节的锁定元数据

### 4.1 片段级（front matter）

片段文件顶部可带 front matter：

```markdown
---
id: role-worker
role: worker
locked: false
---
```

- 允许键：`id`（必需，可寻址片段 id，2–48 位小写 ASCII 字母/数字/连字符，规则同 Schema `slug`）、`role`（可选，仅内置角色模板使用）、`locked`（可选布尔，默认 `false`）。
- `locked: true` 表示整个片段（含全部节）锁定。
- 未知键、缺少 `id`、不可解析或非法 `locked` 值按第 6 节退出码处理（元数据畸形属于不可判定 exit 2；缺必需键等确定性错误 exit 1）。

### 4.2 节级（锁定标记）

节标记必须独占一行，紧邻标题之前：

```markdown
<!-- bpc.manage:section id=identity-anchor locked=true -->
## Identity anchor
...
<!-- /bpc.manage:section -->
```

- 结束标记 `<!-- /bpc.manage:section -->` 可选；省略时该节持续到下一个节标记或同级/更高级标题之前。
- `locked` 只接受 `true` / `false`；其他值或畸形标记属于不可判定 exit 2。
- 编译器元数据（front matter、节标记与结束标记）不得出现在编译后的常驻指令中。
- 可寻址地址：片段 `fragment-id`，节 `fragment-id#section-id`。

## 5. 红线锁定规则（`locked: true`）

### 5.1 优先级与层序

- **`locked: true` 优先级最高**：有效锁定 = 片段 `locked: true` 或其所在节 `locked: true`。任何下层定义、冲突定义或声明 override 都不能覆盖锁定目标。
- `includes` 数组按顺序处理，越靠前层级越高，越靠后层级越低。
- 任何地址（片段或节）出现多个定义时：
  - 只要其中任一有效定义为 `locked: true`，直接冲突 **exit 1**；声明 override 也不能放行。
  - 全部为非锁定时，必须存在匹配的已声明 override；未声明 override 的冲突 **exit 1**。
- 同一片段内重复节 id 属于畸形元数据，按第 6 节返回 **exit 2**；跨片段地址重复按上述冲突规则处理。
- 锁定状态属于目标身份的一部分；下层不得改变锁定状态。

### 5.2 Override 声明方式

仅能通过 manifest 的 `overrides` 数组显式声明：

```json
"overrides": [
  {
    "target": "role-worker#format-and-aesthetic-ruler",
    "with": "local:fragments/worker-format-patch.md",
    "reason": "部署方需要更简短的格式标尺"
  }
]
```

- `target`：非锁定地址 `fragment-id` 或 `fragment-id#section-id`。
- `with`：替换片段引用（`builtin:` 或 `local:`，可带 `#section-id`）。
- `reason`：必填、非空，保证 override 显式可审阅。
- 未声明的冲突一律 exit 1；声明针对锁定目标、或 `with` 再次重定义锁定 id，一律 exit 1。
- 对同一 `target` 存在多条互相冲突的 override 声明时，编译器不猜测权威声明，返回 **exit 2**（不可判定）。
- 指向不存在目标的悬空 override 声明属于确定性校验错误，exit 1。

### 5.3 锁定中文红线片段（`manifest.policy`）

- `manifest.policy` 可指向一个 md 片段（`local:` 或 `builtin:`，带必需 front matter `id`；不能带 `#section`，必须整片段引用）。
- 该片段必须声明 `locked: true`（缺少 `locked: true` exit 1）；其片段级地址与全部节地址都按锁定处理，参与第 5.1 的锁定冲突检查。
- 若该片段带 `role`，必须属于当前清单允许的模板集合；其正文变量仍按第 3 节白名单与 fail-closed 规则校验。
- 命中 `policy` 时，编译器跳过内置角色模板中 id 为 `hard-red-lines` 的节定义，并在原位置输出 `policy` 片段的全部内容（若内置模板中没有该节，则在编译输出末尾输出）；未声明 `policy` 时使用内置英文硬红线。
- 公开示例 `examples/shared/policy.md` 使用中性占位符与中文通用硬红线，展示本地锁定替换路径。

## 6. 预算、编译输出与命令

### 6.1 预算与当前策略

- 当前策略 = **精简编译内联 + 深层文档按需只读安装**：
  - 常驻编译内联建议 1500–2600 字符；默认 `warn_chars = 2600`（超过只告警，exit 0）；`max_chars = 3800` 为硬上限（超过 exit 1）。旧配置省略 `budget` 时也采用 2600/3800。
  - 3800 字符硬上限为宿主 `updateBot` 的 4000 字符限制留出余量；`warn_chars` 不得大于 `max_chars`（违例 exit 1）。
  - 编译器同时输出 `chars` 与估算 token：`estimated_tokens = ceil(chars / 4)`（粗略估算，不声称精确分词）。
- 深层内容只放 `on_demand` 指针（trigger 词 + 真实可读安装路径），不内联进常驻指令；编译产物不得出现悬空 `local:on_demand/...` 或 `builtin:on_demand/...` 符号引用。
- 必须删除与宿主 MCP Tool Schema 重复的操作手册：工具参数以宿主 MCP Tool Schema 为唯一来源，模板只保留极简清单与指针。
- 部署与回滚只允许走宿主 `updateBot`；严禁绕过 `updateBot` 直接调用私有 API。

### 6.2 `on_demand` 只读安装与校验

- 安装根解析顺序（仅对含 `on_demand` 的清单）：`--install-root` 显式参数 > manifest `on_demand_install_root`（相对路径按 `--local-root` 解析）> 宿主数据库 `$CODYNC_HOME/codync.db` 中匹配 `deploy.target` 的 bot 的 `config.cwd` > `$CODYNC_HOME/bots/<bot-id>/workspace`。无法确定安装根、宿主数据库缺失或目标不可解析返回 exit 2；不含 `on_demand` 的清单不解析安装根、不依赖宿主。
- 宿主依赖口径：`validate-profile` 与文件对比 `diff --left/--right` 无条件不依赖 codync-host 运行时；`validate`/`build`/`install-on-demand`/`diff --against` 仅在清单不含 `on_demand` 或显式提供 `--install-root`/`manifest.on_demand_install_root` 时不依赖宿主；`check-live`/`diff --live`/`apply`/`rollback` 始终依赖宿主运行时（`$CODYNC_HOME/codync.db` 与 `$CODYNC_HOME/token`，`apply`/`rollback` 另经宿主本地 `updateBot` API）。
- 安装根经符号链接循环检查后必须位于公开仓库目录树之外；位于公开仓内返回 exit 2。
- 每个 `on_demand` 文档安装到 `<install-root>/bpc.manage/on_demand/<id>.md`，路径逐级拒绝符号链接组件与逃逸安装根的解析结果（exit 2）；写入使用临时文件 + `fsync` + `os.replace` 原子替换，POSIX 权限 `0444`（只读）。
- 源文档读取字节并校验 UTF-8；源文件缺失/不可读（含不是普通文件）exit 2，编码非法（非法 UTF-8）exit 1；源引用越出 `local:`/`builtin:` 根按 exit 1 拒绝。已安装目标为普通可读文件、POSIX 只读、内容 SHA-256 与源文档一致；缺失/可写/hash 漂移 exit 1，符号链接/不可读 exit 2。
- `install-on-demand` 编译后执行安装；`validate`、`build`、`diff --against`、`diff --live`、`check-live`、`apply` 均校验已安装目标的存在、可读性、只读权限与内容 hash。`install-on-demand --dry-run` 只展示计划安装/未变状态，不写盘。
- 编译输出 `## On-demand pointers` 的每行输出 `- {id}: triggers [...] -> {真实安装路径}`；条目带 `summary` 时在行末追加 ` - {summary}`。安装路径使用完整可读路径，便于 bot 直接读取。

### 6.3 命令

CLI 入口（在仓库根目录执行，纯 Python 3.12 标准库）：`python3 extensions/bpc.manage/scripts/bpc_manage.py <cmd>`；完整示例见 README 的命令用法。

| 命令 | 作用 | 写入 |
|---|---|---|
| `validate-profile --profile FILE` | 只校验 `team_profile.json` Schema 与变量来源安全 | 不写、不联网 |
| `validate` | 静态校验 `team_profile.json`、manifest、片段元数据、锁定、override、`policy`、变量白名单、预算与已安装 `on_demand` 目标 | 不写、不联网 |
| `build --out FILE` | 编译常驻指令并确定性写入 `--out` 指定的文件（须在公开仓库之外，临时文件 + `fsync` + `os.replace` 原子写入），输出字符数、估算 token、`bundle_sha256` 与预算状态 | 只写 `--out` 指定文件 |
| `install-on-demand [--dry-run]` | 编译后将 `on_demand` 文档原子安装到只读标准路径并校验 | 只写 `<install-root>/bpc.manage/on_demand/` |
| `diff` | 只读对比：`--against FILE` 对比编译结果与本地快照；`--live` 对比编译结果与线上 Bot（读 `$CODYNC_HOME/codync.db` 与 `$CODYNC_HOME/token`）；`--left FILE --right FILE` 对比任意两份文件 | 只读 |
| `check-live` | 只读漂移检查：编译结果与线上 Bot 是否一致（读 `$CODYNC_HOME/codync.db` 与 `$CODYNC_HOME/token`） | 只读 |
| `apply` | 校验与预算通过后，把回滚快照写入状态目录（默认 `$CODYNC_HOME/bpc.manage/state`，可用 `--state-dir` 覆盖），仅通过宿主 `updateBot` 写入 `deploy.target`，并从宿主数据库回读校验 hash；`--dry-run` 不发请求、不写快照，但仍需可读 token 与可解析的线上目标 | 本地回滚快照 + 仅经 `updateBot` |
| `rollback --snapshot FILE` | 读取 `bpc.manage/rollback/v1` 快照的 `previous_description`，先原子写入记录当前描述的新快照，再仅经 `updateBot` 恢复目标 bot 并从宿主数据库回读校验 hash；`--dry-run` 不发请求、不写新快照，但仍需可读 token、合法 `CODYNC_PORT`、可读宿主数据库与目标 bot | 新回滚快照 + 仅经 `updateBot` |

`--codync-home` 仅在 `validate`、`build`、`install-on-demand`、`diff`、`check-live`、`apply`、`rollback` 中受支持（`validate-profile` 只接受 `--profile`，不提供 `--codync-home`）。`--install-root`、`--local-root`、`--builtin-root` 由 `validate`/`build`/`install-on-demand`/`diff`/`check-live`/`apply` 共用。`validate-profile` 仅 `--profile`；`build` 另需 `--out`；`install-on-demand` 另支持 `--dry-run`；`diff` 另支持 `--against`、`--live`、`--left`/`--right`；`apply` 另支持 `--state-dir` 与 `--dry-run`；`rollback` 支持必需的 `--snapshot` 及 `--codync-home`、`--state-dir`、`--dry-run`。路径解析失败（例如 symlink loop 的片段引用、`--local-root`、`--builtin-root`、`--out`、`--state-dir`、`--install-root`）按 exit 2 受控拒绝：打印 `bpc.manage: error:`，不打印 traceback，不写盘。

`rollback` 快照校验：快照缺失/不可读/非 UTF-8 exit 2；JSON 非对象、`schema != "bpc.manage/rollback/v1"`、缺少 `target`/`bot_id`/`previous_description`/`previous_sha256`、字段类型错误、字段字符串含不可编码的 lone surrogate、`previous_sha256` 与实际内容不符、`previous_chars` 与实际长度不符 exit 1；任何校验都在创建或修改状态目录之前完成。回滚按 `bot_id` 定位目标；`target` 仅作展示与审计，但若 `target` 在宿主数据库中唯一匹配到另一个 bot 记录则 exit 1 拒绝：精确 id 匹配对任意记录（含已删除、group、hidden 或配置畸形）生效，完整名称与名称词回退匹配仅考虑活动 bot。当前描述已等于 `previous_description` 时返回 0 且不发请求/不写新快照。实际恢复写入前必须成功原子写入新快照；`updateBot` 失败 exit 2、回读不一致 exit 1，错误消息包含新快照路径；所有错误输出中的 token 替换为 `[REDACTED]`。

### 6.4 退出码语义

| 退出码 | 含义 | 示例 |
|---|---|---|
| `0` | 成功（允许告警） | 编译成功；仅触发 `warn_chars` 告警；`check-live` 一致；`apply`/`rollback` 成功 |
| `1` | 确定性校验失败或冲突 | Schema 不合法；未知/缺值变量；输入字符串含不可编码的 lone surrogate；team_profile/manifest 缺失、不可读、非 UTF-8 或不是合法 JSON 对象；普通片段（includes/override/policy）缺失、不是普通文件或越出根（悬空引用）；缺少 front matter 必需 `id`；缺失必需角色或所选可选角色 lead 未配置；占比之和不为 100；`warn_chars` 大于 `max_chars`；超过 `max_chars`；未声明 override 的冲突；override 指向锁定目标；锁定定义碰撞；`policy` 未锁定或引用节；`on_demand` id 重复、源文档编码非法（非法 UTF-8）或源引用越出根、已安装目标缺失/可写/hash 漂移；`diff` 发现差异；`check-live` 发现漂移；`apply`/`rollback` 回读不一致；`rollback` 快照不合法（含 `target`/`bot_id` 交叉校验冲突） |
| `2` | 不可判定（编译器不猜测，交人裁定） | front matter/节标记语法畸形或 `locked` 值非法；同一片段内重复节 id；同一 target 的冲突 override 声明；锁定元数据互相矛盾；路径解析失败（如 symlink loop）；普通片段不可读（IO 错误）或非 UTF-8；`on_demand` 安装根无法确定/位于公开仓内/目标含符号链接或逃逸/源文档缺失或不可读/目标不可读；`diff` 输入文件不可读（含缺失或非 UTF-8）；无法读取线上状态/宿主 token/数据库；宿主 API 失败；`rollback` 快照不可读/非 UTF-8；命令行用法错误 |

退出码 1 或 2 时不得写出产物或执行部署。

## 7. 角色模板

`templates/roles/` 下四套通用脱敏模板：`admin.md`、`lead.md`、`worker.md`、`lens.md`。它们只含通用职责、交互模式默认值、清单式触发词/指针、锁定的 Identity Anchor 与 Hard red lines，以及格式/审美标尺；不含私人姓名、公司名、路径或真实 bot id。Identity Anchor 额外注入 `Governance role: {{bot.governance_role}}. Capabilities: {{bot.capabilities}}.`。各模板默认交互模式：

- `admin.md`：X-as-a-Service（策略/部署/回滚规划用限时 Collaboration；帮助定义配置用 Facilitating）。
- `lead.md`：默认模式来自 profile/manifest（Schema 默认 X-as-a-Service，80/15/5）；限时 Collaboration 用于有界计划、拆解与冲突处理，计划达成后回到 X-as-a-Service；帮助他人形成自己的决定用 Facilitating。
- `worker.md`：X-as-a-Service（仅在被明确开启限时问题窗口时用 Collaboration）。
- `lens.md`：X-as-a-Service（独立评审；被要求时用限时 Collaboration 讨论；Facilitating 仅用于帮助对方形成自己的问题）。

`role: "member"` 的模板选择完全由成员 `governance_role` 与 `capabilities` 驱动（见第 2 节绑定表）；若清单未显式包含内置角色模板，编译器自动前置默认模板。清单声明 `policy` 时，内置模板的 `hard-red-lines` 节被该锁定片段替换。

## 8. 当前范围

- 当前交付规格、Schema（含两级组织模型、成员治理角色/能力标签、旧形状兼容）、角色模板、占位符示例、纯标准库编译器实现（`validate-profile` / `validate` / `build` / `install-on-demand` / `diff` / `check-live` / `apply` / `rollback`）、离线单测与变异测试；不引入第三方运行时依赖；不改 `outreach` 5 个核心模块与 `blackboard` 现有行为。
- `team_profile.json` 到 `outreach/group_policy.json` 与 `blackboard/team_bindings.json` 的投影、以及三端一致性联检，由仓库根入口 `codync-diy sync` / `codync-diy check` 实现；根入口只通过子进程调用扩展脚本，不跨扩展 import。
- 示例文件中的组织名、机器名、角色名与目标均为占位符；真实部署数据永不进入公开仓库。
