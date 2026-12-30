# bpc.manage Spec v1

**Status: Spec v1 / compiler 0.6.1 implemented.** 本文件是 `bpc.manage` 常驻指令与规则编译器的规范；编译器入口为 `scripts/bpc_manage.py`，离线单测与变异测试位于 `tests/`。Schema 标识保持 `bpc.manage/v1`，团队配置保持加法式、向后兼容。0.6.0 新增由 lead 存在性派生的 `governance.mode`（`mbe_with_lead` / `single_admin`）与五个 `governance.*` 注入变量；四套公共角色模板已升级到 Codync 2.66.1 原生协作契约：模式感知治理范围规则、原群公开收尾契约（never use private chat）、`governance.send_message` / `governance.collab` / `governance.last_tagged` 规则和校准后的主群命令边界规则（含群消息体量边界精确句子，lead 另有 `lead.intake` 规则）。

## 1. 命名与范围

- 扩展名、目录名、文档标题统一为 `bpc.manage`；目录是 `extensions/bpc.manage/`，与 `extensions/blackboard/` 等扩展并列（`extensions/outreach/` 已退役归档，非 active 依赖）。
- 文档 schema 标识统一为 `bpc.manage/v1`，出现在 `team_profile.json` 与每个 bot 的清单（manifest）的 `schema` 字段中。
- 工具与私人内容 100% 物理分离：公开仓库只放规格、Schema、通用脱敏模板与占位符示例；真实组织名、角色人名、私人路径、真实 bot id、部署数据只存在于公开仓库之外的私人部署配置目录，永不提交。
- 公开仓库受 CI sanitization gate 扫描；门禁使用固定禁止词表拦截已知内部名称，不能覆盖通用公司名、内部路径或真实 bot id，其余内容依赖人工评审。
- `team_profile.json` 由 `bpc.manage` 与根入口 `codync-diy sync/check` 共同消费；根入口把同一份配置投影到 `blackboard`（legacy `outreach` 投影已退役跳过），`bpc.manage` 不跨扩展 import。

### 1.1 三层模型

1. **Layer 1（公开角色模板）**：`templates/roles/{admin,lead,lens,worker}.md`，只含通用角色原型行为与源码变量占位符；每套模板仅声明三个保留节 `identity`（锁定）、`core-reflexes`（非锁定）、`hard-prohibitions`（锁定），编译目标为 2000 字符以内（含一个 `org-index` resident 指针时仍不触发 `warn_chars=2000` 告警）。
2. **Layer 2（清单与编译器）**：每个 bot 的 manifest 绑定角色、包含片段、预算、`on_demand` 指针与部署目标；编译器按固定顺序合并保留节、校验地址/锁定/override/变量/预算、合并带有 `rule_id` 的保留节规则、检测重复规则行；当编译计划存在任何保留节贡献时自动执行 `--strict-layers` 分层扫描（可用 `--strict-layers` / `--no-strict-layers` 强制开启或关闭）。
3. **Layer 3（本地组织/部署文档）**：公司/组织专属规则、角色档案、流程清单等放在公开仓之外的 `local:` 文档，经 `on_demand` 只读安装到 bot 工作区；常驻文档通过 `resident` 指针引用索引（如 `org-index`），非 `resident` 的层三文档 `resident: false` 仍安装并校验 hash/权限，但不进入编译后的指针节。公开层不得出现公司名、人名、组织术语或私人路径。

## 2. 输入模型

`bpc.manage` 的输入是 `team_profile.json`，再加每个 bot 的清单和 md 片段。

1. **`team_profile.json`**（仓库根共享 `schemas/team-profile.schema.json`，唯一 profile Schema）：泛化组织配置；`bpc.manage`、`blackboard` 与根入口共同消费同一份配置，黑板的协作运行配置位于可选 `blackboard` 块中。示例见 `schemas/examples/team_profile.example.json` 与 `schemas/examples/team_profile.legacy.example.json`。
   - `schema`：必需，固定为 `bpc.manage/v1`。
   - `company`：必需，`{ id, name }`（可选 `description` 备注，不注入指令），当前活动公司。
   - `organization`：可选，`{ id, name }`（可选 `description`）；缺省时 `organization.*` 变量回退到 `company`。
   - `companies`：可选非空数组，每项 `{ id, name }`（可选 `description`）；id 必须唯一，且必须包含与活动 `company` 的 id 与 name 完全一致的一项（两级组织模型）。`manifest.company` 可显式选择活动公司或 `companies[]` 中声明的任意公司 id；所选条目的 `id` / `name` 分别注入 `{{company.id}}` / `{{company.name}}`，未指定时活动公司仍是默认值。
   - `members`：可选成员映射（键为 slug），每个成员必须带 `governance_role ∈ {admin, lead, member}`，可选多选 `capabilities` 标签数组（最多 32 个、不可重复，元素匹配 `^(worker|lens):[a-z0-9][a-z0-9_-]{0,47}$`），可选 `company`（必须属于已知公司集合）。成员条目仍包含 `name`、`title`、`identity_anchor`，可选 `interaction_mode` 与 `notes`。使用 `members` 时至少包含 1 个成员；旧的 `admin` / `workers` / `lenses` 字段仍可与 `members` 并存并各自接受校验。
   - 旧形状（无 `members`）：`admin`、`workers`、`lenses` 均必需；`admin` 若带 `governance_role` 必须为 `admin`，`workers`/`lenses` 条目若带 `governance_role` 必须为 `member`。旧形状示例见 `schemas/examples/team_profile.legacy.example.json`。
   - `lead`：可选单例；缺省时 `team_profile` 本身仍合法并派生 `single_admin`，但 `role: "lead"` 的清单在旧形状下失败，除非 `members` 中存在匹配的 `governance_role: "lead"` 成员。存在唯一 lead（旧 `lead` 槽位或 `members[*].governance_role=="lead"`）时派生 `mbe_with_lead`；同一键在旧槽位与成员中重复声明时去重；多个或冲突 lead 声明 fail closed。
   - `outreach`：已退役/归档的 legacy outreach 块，schema 为历史兼容保留；允许键为 `briefing_mode`（1–64 字符字符串）、`chief`（0–200 字符字符串）、`allow_cross_group_reach`（布尔）、`brief_quota_without_boss`（0–1000 整数）、`strict_workorder`（布尔）、`brief_template` / `closing_hint_template` / `closing_nudge_template`（1–4000 字符字符串）；根入口 `sync/check/doctor/init/status` 不写入、消费或投影该块（profile 校验仍按 schema 校验其形状以兼容旧配置），也不访问 `outreach/group_policy.json`。
   - `blackboard`：可选协作运行块（`primary_group`、`quiet_when_human_away`、`terminal_brief_max_chars` 1..150、`lenses` 1..32、`transport` 两个必须为 `false` 的开关），由 `blackboard` 扩展从同一份共享 profile 消费；`lenses` 各项含 `bot`、`scope_globs`、`allowed_patch_globs`、可选 `mode`/`rubric_path`，模式与 glob 约束与共享 Schema 一致。共享 Schema 与 `bpc.manage` 允许仅用编译的 profile 省略该块；`blackboard` 运行时要求该块存在，并额外校验角色/成员标识唯一、lens bot 引用与 capability 模式一致。
   - 角色条目（含 `members` / `admin` / `lead` / `workers` / `lenses` 任一）允许键：必需 `name`、`title`、`identity_anchor`；可选 `interaction_mode`、`notes`、`governance_role`、`capabilities`、`company`。
2. **每个 bot 的清单**（`schema/manifest.schema.json`）：`schema`、`id`、`company`、`role`、`interaction_mode`、`includes`、`on_demand`、`on_demand_install_root`、`policy`、`overrides`、`budget`、`deploy`。
   - `role` 可取 `admin` / `lead` / `worker` / `lens` / `member`。
   - `includes`：`role: "member"` 时可为空数组并在无内置角色模板时自动前置默认模板；其他角色仍须非空。
   - `on_demand_install_root`：可选，1–1000 字符且不得含变量语法；用作 `on_demand` 安装根（相对 `--local-root` 解析）。
   - `policy`：**仅旧格式**；可选片段引用（`builtin:`/`local:`，不能带 `#section`，不得含 `..` 或 `//`），指向替换旧片段 `hard-red-lines` 节的锁定片段。若包含任何保留四节模板节，manifest 声明 `policy` 一律 exit 1（公司规则属于 Layer3 本地组织文档；新 manifest 省略 `policy`）。
   - `on_demand` 每项允许 `id`、`ref`、`triggers`（1–32 个非空唯一触发词）、可选 `summary`、可选 `resident`（布尔，默认 `true`）；`id` 在同一清单中不可重复，整项不可重复。`resident: false` 的条目仍读取、规划、`install-on-demand` 安装、hash 与权限校验，但不生成编译指针。
   - `budget` 默认 `warn_chars = 2000`、`max_chars = 3800`；推荐编译区间约 1000–2000 字符；`warn_chars` 不得大于 `max_chars`。
3. **md 片段与节**：角色模板或部署方片段，可带片段级 front matter 和节级锁定标记（见第 4、5 节）。

清单 Schema 与仓库根共享的 `schemas/team-profile.schema.json` 各自定义了共用的 `slug` / `interactionMode` 等 `$defs`，修改时须保持语义同步；Team Profile 只保留根共享这一份，不在扩展目录复制第二份。

角色绑定规则（旧槽位优先，其次回退到 `members[manifest.id]`）：

| `manifest.role` | 选中的 `team_profile` 条目 | 缺失时行为 | 允许模板 / 默认模板 |
|---|---|---|---|
| `admin` | 有 `team_profile.admin` 用它；否则 `members[manifest.id]` 且 `governance_role=admin` | 两者都没有 exit 1 | `admin` / `admin` |
| `lead` | 有 `team_profile.lead` 用它；否则 `members[manifest.id]` 且 `governance_role=lead` | 两者都没有 exit 1（不合成替身） | `lead` / `lead` |
| `worker` | 有 `team_profile.workers[manifest.id]` 用它；否则 `members[manifest.id]` 且 `governance_role=member` 并带 `worker:*`；若 id 在 `lenses` 或不在 `members` 仍报缺绑定 | 缺失或能力不匹配 exit 1 | `worker` / `worker` |
| `lens` | 有 `team_profile.lenses[manifest.id]` 用它；否则 `members[manifest.id]` 且 `governance_role=member` 并带 `lens:*`；若 id 在 `workers` 或不在 `members` 仍报缺绑定 | 缺失或能力不匹配 exit 1 | `lens` / `lens` |
| `member` | 必须 `members[manifest.id]` | 缺失 exit 1 | `governance_role=admin`→`{admin}`；`lead`→`{lead}`；`member` 按能力：`worker:*` 加 `worker`，`lens:*` 加 `lens`；两者都有时默认 `worker`（不可同时引用两套模板：每套模板含锁定 `identity`，重复贡献会 exit 1），两者都无 exit 1 |

- 若 `manifest.role == "member"` 且 `includes` 中没有任何内置角色模板（`builtin:templates/roles/*.md`），编译器自动在 `includes` 最前前置默认模板 `builtin:templates/roles/<default_template>.md`。
- 角色条目若带 `company`，必须属于 `team_profile` 的已知公司集合（`company.id` 及 `companies[].id`）；编译时还必须等于 `manifest.company`，否则 exit 1。
- `manifest.company` 必须是 `team_profile.company.id` 或 `team_profile.companies[].id` 中声明的公司 id（未知公司 exit 1），且必须通过 slug 校验；`organization.id` / `organization.name` 始终来自 `team_profile.organization`（缺省回退到活动公司），不会随 `manifest.company` 改变。

## 3. 变量注入规范

### 3.1 语法与白名单

变量写成 `{{variable.path}}`（花括号内两侧允许空白）。只允许以下 19 个变量，均为纯文本替换：

| 变量 | 来源 | 说明 |
|---|---|---|
| `organization.id` | `team_profile.organization.id`，缺省回退 `company.id` | 组织标识键 |
| `organization.name` | `team_profile.organization.name`，缺省回退 `company.name` | 组织显示名 |
| `company.id` | `manifest.company` 对应条目（活动公司或 `companies[]` 中显式选择项）的 `id` | 选中公司标识键 |
| `company.name` | `manifest.company` 对应条目（活动公司或 `companies[]` 中显式选择项）的 `name` | 选中公司显示名 |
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
| `governance.mode` | 由 lead 存在性派生（非信任存储字段） | `mbe_with_lead`（存在唯一 lead）或 `single_admin`（无 lead） |
| `governance.admin_scope` | 派生治理模式 | `mbe_with_lead`：admin 退出日常热路径，仅在 4 类显式例外介入（跨公司/跨群边界冲突；`BLOCKED_FOR_HUMAN` 或 exit 2 不可判定；正式发布/删库/公开推送等不可逆高风险最终升级；boss 离线时显式 `handoff_commander` 接管）；`single_admin`：admin 是日常工作默认 commander，负责例行分发、验证协调与原群公开收尾 |
| `governance.lead_scope` | 派生治理模式 | `mbe_with_lead`：lead 负责日常分发、独立验证协调及原群例行任务收尾，不把例行任务转给 admin；`single_admin`：lead 不参与编译，日常指挥交回 admin 并在原群汇报 |
| `governance.worker_scope` | 派生治理模式 | `mbe_with_lead`：在原群向 lead 汇报例行结果与收尾，绝不经私聊 `private chat` 向 admin 发送账本回执；`single_admin`：在原群向 admin commander 汇报结果与收尾，绝不经私聊 `private chat` 发送账本回执 |
| `governance.lens_scope` | 派生治理模式 | 与 `worker_scope` 相同的汇报与收尾归属约束（按治理模式指向 lead 或 admin，禁止私聊 `private chat` 账本回执） |

### 3.2 自动注入规则

- **Identity 自动注入**：角色模板的 `identity` 保留节标记为 `locked: true`，标题固定为 `# Identity`，正文一行使用白名单变量占位符（`You are {{bot.name}} ({{role.title}}, {{role.kind}}) in {{company.name}}. Governance role: {{bot.governance_role}}. Capabilities: {{bot.capabilities}}. {{identity.anchor}}`），不得写死身份值。编译器全片段范围内要求 `identity` 恰好只有一个贡献者且锁定（>1 或未锁定 exit 1）；清单与下层片段不得重写保留节。
- **交互模式自动注入**：按字段逐级取值，优先级 `manifest.interaction_mode` > 角色条目 `interaction_mode` > Schema 默认值。默认 `default = "x-as-a-service"`；默认占比 `x_as_a_service=80`、`collaboration=15`、`facilitating=5`。解析后的三档占比之和必须为 100，否则 exit 1。`{{interaction.mode}}` 注入默认模式名，`{{interaction.mix}}` 注入渲染后的占比字符串。
- **治理模式自动注入**：`governance_mode(profile)` 由 lead 存在性派生，绝不信任运行态 profile 中的 `mode` 字段。原始 profile 检查旧 `lead` 槽位或 `members[*].governance_role == "lead"`（旧槽位键 `lead` 与成员键 `lead` 去重；多个或冲突 lead 抛 `ProfileValidationError`）；运行态 profile 检查 `governance.lead` 是否存在。存在唯一 lead 为 `mbe_with_lead`，否则为 `single_admin`。运行时完整校验把派生 `mode` 写入 `governance.mode`；非 blackboard 局部校验也返回 `governance: {mode: ...}` 且不要求 blackboard 块。`governance.*` 五个变量由共享 profile 派生后注入模板，模板不接收外部传入的 scope 值。
- 替换为**单遍扫描**：变量值写入后不再被当作模板二次展开；来源值中出现 `{{` 或 `}}` 时在校验阶段拒绝，exit 1。

### 3.3 缺失可选角色（如 `lead`）与治理模式

- 旧形状下 `team_profile.lead` 缺失时 `team_profile.json` 仍然合法并派生 `single_admin`；`admin`、`workers`、`lenses` 不受影响。
- 编译器**不合成** lead 身份、不回退到 admin 或其他角色；只有 `members` 中存在匹配 `governance_role: "lead"` 的成员时，`role: "lead"` 清单才会经成员回退绑定成功。
- 任何 `role: "lead"` 的 manifest 无匹配条目时校验失败，exit 1，诊断说明可选角色 lead 未配置或缺少对应成员。
- 变量白名单不包含任何 `lead.*` 变量；出现此类引用按未知变量处理，fail closed exit 1。
- `single_admin` 下不编译 `lead` 模板；`admin`/`worker`/`lens` 模板仍注入 `governance.mode=single_admin` 与对应 scope 文案（admin 为默认 commander，其余向 admin 汇报并在原群收尾）。
- 公开模板中的共享通信/命令边界规则精确文案（四套模板均嵌入，rule id 分别为 `governance.closeout` / `governance.send_message` / `governance.collab` / `governance.last_tagged` / `governance.main_chat` / `governance.worktree`）：
  - `WHEN closing a group-origin task -> DO origin-group closeout; NEVER use private chat.`
  - `WHEN requesting or delegating to another bot -> DO call native send_message with concise structured payload (<=500 chars: task_id, goal, worktree path/SHA); NEVER rely on @-mention in text (wakes nobody; counts as stray_mention).`
  - `WHEN executing multi-role coding/review work -> DO run codync-diy wt open + collab run inside native add_task thread; report concise result with artifact path/SHA (or native publish_artifact).`
  - `WHEN acting as the last-tagged member in a multi-tagged group round -> DO synthesize prior members' answers into one concise conclusion.`
  - `WHEN heavy builds/tests/code edits -> DO background add_task; NEVER mutate code or run >15s in main chat; read-only facts ok. Group msg >500 chars/>1600 UTF-8 bytes: save to file; post <=400-char summary + absolute path + sha256.`
  - `WHEN coding -> DO codync-diy wt open/close --project P --bot B --task T; NEVER use main checkout, /tmp, or am worktree create.`
  - lead 模板另有 rule id `lead.intake`：`WHEN human review >500 chars or >1600 UTF-8 bytes -> DO read shared/inbox/LATEST.json; post <=400-char summary + absolute path + sha256.`
  - 本地 override `governance.main_chat` 时必须保留规则句 `WHEN heavy builds/tests/code edits -> DO background add_task; NEVER mutate code or run >15s in main chat; read-only facts ok. Group msg >500 chars/>1600 UTF-8 bytes: save to file; post <=400-char summary + absolute path + sha256.`，不得丢弃 >15s 与群消息体量边界契约。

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
<!-- bpc.manage:section id=identity locked=true -->
# Identity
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
    "target": "legacy-worker#format",
    "with": "local:fragments/worker-format-patch.md",
    "reason": "旧格式片段需要更简短的格式标尺"
  }
]
```

- `target`：非锁定地址 `fragment-id` 或 `fragment-id#section-id`。
- `with`：替换片段引用（`builtin:` 或 `local:`，可带 `#section-id`）。
- `reason`：必填、非空，保证 override 显式可审阅。
- 未声明的冲突一律 exit 1；声明针对锁定目标、或 `with` 再次重定义锁定 id，一律 exit 1。
- 对同一 `target` 存在多条互相冲突的 override 声明时，编译器不猜测权威声明，返回 **exit 2**（不可判定）。
- 指向不存在目标的悬空 override 声明属于确定性校验错误，exit 1。

### 5.3 锁定中文红线片段（`manifest.policy`，仅旧格式）

- `manifest.policy` 仅保留用于旧式片段中 id 为 `hard-red-lines` 的节替换；**不得**与保留四节模板混用：若包含的任何片段贡献了保留节（`identity` / `core-reflexes` / `hard-prohibitions`），manifest 声明 `policy` 一律 exit 1，并提示把公司/组织规则移到 Layer3 本地组织文档。
- `manifest.policy` 可指向一个 md 片段（`local:` 或 `builtin:`，可带 front matter `id` 与节；不能带 `#section`，必须整片段引用）。
- 该片段必须声明 `locked: true`（缺少 `locked: true` exit 1）；其片段级地址与全部节地址都按锁定处理，参与第 5.1 的锁定冲突检查。
- 若该片段带 `role`，必须属于当前清单允许的模板集合；其正文变量仍按第 3 节白名单与 fail-closed 规则校验。
- 命中 `policy` 时，编译器跳过被包含旧片段中 id 为 `hard-red-lines` 的节定义，并在原位置输出 `policy` 片段的全部内容（若片段中没有该节，则在编译输出末尾输出）；未声明 `policy` 时使用旧片段自身的 `hard-red-lines`。
- 公开示例 `examples/shared/policy.md` 保留为旧格式锁定片段示例，展示旧规则的本地锁定替换路径；新 manifest 示例不再声明 `policy`。

### 5.4 保留四节模板与合并契约

保留节 id 与固定标题（编译器按以下固定顺序输出，每个标题只出现一次）：

| 保留节 id | 固定标题 | 锁定要求 |
|---|---|---|
| `identity` | `# Identity` | 必须 `locked: true`，全片段恰好 1 个贡献者 |
| `core-reflexes` | `# Core Reflexes (WHEN -> DO)` | 可为非锁定；可由多个不同片段合并 |
| `hard-prohibitions` | `# Hard Prohibitions (NEVER)` | 锁定状态不阻止跨片段合并，但保持锁定元数据约束 |

- 编译器全局收集被包含片段中的保留节，按 `identity` → `core-reflexes` → `hard-prohibitions` 顺序输出；贡献正文为节行去掉标题行后按 include 顺序以单个换行连接（裁剪首尾空行）。每个贡献者正文必须非空，否则 exit 1。
- `identity` 出现 >1 个贡献者或唯一贡献者未锁定均 exit 1。
- `core-reflexes` / `hard-prohibitions` 允许多个不同 fragment id 的贡献合并；同一片段地址（`fragment-id#section-id` 被包含两次）仍是重复地址 exit 1。
- **override 禁止**：任何针对保留节（`fragment-id#identity` / `#core-reflexes` / `#hard-prohibitions`）或包含保留节的整片段（`fragment-id`）的 override 一律 exit 1；新模板不可整片段替换。替换片段自身也不得声明保留节。
- **`rule_id` 内联标记**：保留节 `core-reflexes` / `hard-prohibitions` 的 bullet 行可带行尾标记 `- <rule text> <!-- bpc.manage:rule id=<slug> -->`；合法 id 匹配 `^[a-z][a-z0-9._-]{1,63}$`。标记仅允许出现在这两个保留节的 bullet 行；出现在非保留节、身份节、旧片段正文、非 bullet 行、缺少/畸形 id、空 rule 文本或同一片段同一贡献内重复相同 rule_id 均 exit 1。编译输出中标记必须被剥离，且不得残留 `bpc.manage:rule` 文本。
- **保留节合并与 `rule_id` 优先级**：无 `rule_id` 的行沿用 include 顺序拼接；带相同 `rule_id` 的规则先按归一化正文比较：
  - `core-reflexes`：正文归一化后相同则去重并保留首次出现；正文不同时仅允许 `builtin` 与 `local` 两种来源组合（与 include 顺序无关），此时 `local` 行胜出并替换/覆盖该 id 的 builtin 行；两个 builtin 或两个 local 的正文不同则冲突 exit 1。
  - `hard-prohibitions`（锁定）：同一 rule_id 只允许归一化正文完全相同并去重；正文不同无论来源（包括 builtin+local）均按锁定冲突 exit 1，不允许本地替换。
  - 标记在合并前解析、合并后统一渲染，之后才执行 5.5 的重复规则行检测。未带标记的旧片段保持原行为。
- 旧的非保留片段与节仍按 include 顺序在保留节之后渲染，保持旧编译行为（旧锁定/override/重复地址规则继续生效）。
- **编译器独占节**：任何片段声明节 id `on-demand-pointers` 一律 exit 1。
- **规则标记与重复检测的交互**：保留节合并（去重/替换/冲突判定）先于重复规则行检测；输出不得包含 `rule_id` 标记文本，同一保留节输出不得出现重复 rule_id。
- 编译器在所有片段之后、存在至少 1 个 resident `on_demand` 条目时生成 `# On-Demand Pointers` 节；无 resident 条目时不生成该节。指针格式为 `- {id}: WHEN {triggers} -> Read {installed_path}{ - summary}`，计入字符预算。

### 5.5 重复规则行检测

每次编译（含未开启 `--strict-layers`）都会扫描最终编译输出中所有非空、非标题、非 fenced code block 内容行（包括生成的指针 bullet）：

- 归一化：去掉行首列表标记（`-`、`*`、`+` 或 `N.` / `N)`），折叠空白，去掉首尾空白，去掉末尾 `。.;；,，`，casefold。
- 任意归一化行在节内或跨节重复即 exit 1，错误信息给出归一化行、所在节标题与行号；无白名单。
- 仅含标点的行忽略；标题行不参与重复检测；fenced code block 内行忽略。

### 5.6 `--strict-layers` 分层扫描

`validate` / `build` / `install-on-demand` / `check-live` / `apply` 及编译模式的 `diff` 支持全局 `--strict-layers`（透传编译）：

- **扫描源**：所有 resident 被包含片段的原始源文本、旧 `policy` 片段（若有）、resident `on_demand` 条目的 `id` / `triggers` / `summary` 编译元数据。**不扫描**生成的安装路径、非 resident 的 Layer3 文档、manifest/deploy 其他元数据。
- **动态禁止词**：`organization.id/name`、`company.id/name`、`companies[].id/name`、旧形状 `admin` / `lead` / `workers` / `lenses` 的名字与键、`members` 的键与名字、`manifest.id`、`manifest.deploy.target`、`local:orgs/` 下 Layer3 引用的文件 stem（排除通用 `index` / `org`，stem 例如 `AcmeStaff` 可匹配任意大小写写法）。通用治理键 `admin` / `lead` / `worker` / `lens` 不作为键加入（实际人名/键仍加入）。
- **固定禁止项**：路径子串 `/home/`、`/Users/`、`/root/`、`/opt/`、`/srv/`；Windows 盘符模式以字母数字边界起始的 `[A-Za-z]:\` 或 `[A-Za-z]:/`（避免误伤 `http://`）；UNC 路径 `\\server\share` 与 `//server/share`（带 URL 安全边界）；波浪线路径形态 `~/`、`~\`、`~user/`（不误伤 `~1000`）；以及退役工具 id `codync_outreach`、`speak_in_group`、`post_room_line`（大小写不敏感）。
- **匹配**：ASCII 词按非字母数字边界大小写不敏感匹配；非 ASCII 按子串匹配。命中 exit 1，错误命名来源与命中词，并提示把内容移到本地组织层；无 traceback。
- **启用条件（三态）**：`compile_project(strict_layers: bool | None = None)` 中 `None` 表示自动：当编译计划存在任意保留节贡献（`identity` / `core-reflexes` / `hard-prohibitions`）时启用严格扫描，纯旧片段默认不启用；`--strict-layers` 强制启用，`--no-strict-layers` 强制关闭，两者互斥。`validate` / `build` / `install-on-demand` / `diff`（编译模式）/ `check-live` / `apply` / `repair-mirrors` 均接受该三态选项。
- **标题契约**：基础 H1 标题必须依次为 `# Identity`、`# Core Reflexes (WHEN -> DO)`、`# Hard Prohibitions (NEVER)`，每个标题正文必须非空；有至少 1 个 resident `on_demand` 指针时必须追加第四个 H1 `# On-Demand Pointers` 且正文非空；无 resident 指针时 `# On-Demand Pointers` 可省略（若出现也须正文非空）。不得出现额外 H1 或顺序错误，否则 exit 1。

## 6. 预算、编译输出与命令

### 6.1 预算与当前策略

- 当前策略 = **精简编译内联 + 深层文档按需只读安装**：
  - 四节公共模板常驻编译建议约 1000–2000 字符；默认 `warn_chars = 2000`（超过只告警，exit 0）；`max_chars = 3800` 为硬上限（超过 exit 1）。旧配置省略 `budget` 时也采用 2000/3800。
  - 3800 字符硬上限为宿主 `updateBot` 的 4000 字符限制留出余量；`warn_chars` 不得大于 `max_chars`（违例 exit 1）。
  - 编译器同时输出 `chars` 与估算 token：`estimated_tokens = ceil(chars / 4)`（粗略估算，不声称精确分词）。
- 深层内容只放 `on_demand` 指针（trigger 词 + 真实可读安装路径），不内联进常驻指令；编译产物不得出现悬空 `local:on_demand/...` 或 `builtin:on_demand/...` 符号引用。
- 必须删除与宿主 MCP Tool Schema 重复的操作手册：工具参数以宿主 MCP Tool Schema 为唯一来源，模板只保留极简清单与指针。
- 部署与回滚只允许走宿主 `updateBot`；严禁绕过 `updateBot` 直接调用私有 API。

### 6.2 `on_demand` 只读安装与校验

- 安装根解析顺序：`--install-root` 显式参数 > manifest `on_demand_install_root`（相对路径按 `--local-root` 解析）> 宿主数据库 `$CODYNC_HOME/codync.db` 中匹配 `deploy.target` 的 bot 的 `config.cwd` > `$CODYNC_HOME/bots/<bot-id>/workspace`。无法确定安装根、宿主数据库缺失或目标不可解析返回 exit 2。
- 安装根经符号链接循环检查后必须位于公开仓库目录树之外；位于公开仓内返回 exit 2。
- 每个 `on_demand` 文档安装到 `<install-root>/bpc.manage/on_demand/<id>.md`，路径逐级拒绝符号链接组件与逃逸安装根的解析结果（exit 2）；写入使用临时文件 + `fsync` + `os.replace` 原子替换，POSIX 权限 `0444`（只读）。
- 源文档读取字节并校验 UTF-8；源文件缺失/不可读 exit 2，编码非法 exit 1。已安装目标为普通可读文件、POSIX 只读、内容 SHA-256 与源文档一致；缺失/可写/hash 漂移 exit 1，符号链接/不可读 exit 2。
- `install-on-demand` 编译后执行安装；`validate`、`build`、`diff --against`、`diff --live`、`check-live`、`apply` 均校验已安装目标的存在、可读性、只读权限与内容 hash。`install-on-demand --dry-run` 只展示计划安装/未变状态，不写注册表、不删除文件。
- **安装注册表**：`install-on-demand` 可选 `--state-dir`。注册表启用路径优先级：显式 `--state-dir` > 仅当显式传入 `--codync-home` 或 `CODYNC_HOME` 环境变量非空时的 `<codync-home>/bpc.manage/state` > 否则禁用（空 `CODYNC_HOME` 视为未设置；禁用时保持旧离线行为，不创建/写入真实 `~/.codync`）。注册表文件 `<state-dir>/on_demand-registry.json`，schema 为 `bpc.manage/on_demand-registry/v1`，结构为 `roots[<resolved install_root>][<deploy.target>] = { last_manifest_id, targets: { <entry_id>: { path, sha256 } } }`；状态目录权限 `0700`、文件 `0600`，要求位于公开仓之外且拒绝状态目录/注册表文件为符号链接或非普通文件。损坏/畸形/未知字段/错误 schema 的注册表在安装、清理或覆写前 fail closed（JSON/schema/UTF-8 错误 exit 1，不可读/符号链接/非普通文件 exit 2）。
- **注册表更新与清理**：启用注册表时，仅更新本次 `<resolved install_root>` + `<deploy.target>` 桶，保留其他 root 与其他 target 桶（旧 target 桶不会自动删除，需要时人工清理）；同一 target 不同 root 互相隔离。`--prune` 必须能解析注册表状态目录，否则 exit 2。执行顺序固定为：读取/校验注册表（若启用）→ 安装并校验全部当前条目 → 仅在 `--prune` 时清理 → 最后写入注册表；任何安装/校验失败都不清理、不写注册表。只有当前安装/校验成功且内容字节与 `0444` 权限一致的目标才被记录为已拥有；注册表出现前遗留的未记录文件视为 `skipped_unowned` 并保留（需要时人工一次性清理）。`--prune` 候选必须满足：记录于当前 root+target 桶、不在当前目标集合、未被同 root 其他 target 桶引用（共享路径 `skipped_shared`）、位于精确 `<install_root>/bpc.manage/on_demand` 下且任一组件均非符号链接/不逃逸、为普通文件、当前 SHA-256 等于记录值；被修改的文件保留并报告 `skipped_modified`，无法证明归属的文件不删除。删除只读文件时在需要时尝试授予 owner 写权限（Windows/PermissionError 回退）。`--dry-run` 不写盘、不删除。零条目计划在无 `--prune` 时仍输出 `nothing to install`；带 `--prune` 时解析安装根、加载注册表，并清理当前 root+target 的孤儿条目。
- `on_demand` 条目 `resident`（默认 `true`）：`resident: false` 的 Layer3 文档仍参与解析、源读取、SHA-256 计算、安装计划、`install-on-demand` 写入以及 `validate` / `build` / `check-live` / `apply` 的存在/只读/权限/hash 校验，但不会生成编译指针。
- **非 resident 指针引用校验**：每个非 resident 的 `on_demand` 条目（不限于 `local:orgs/`）的已解析安装路径必须作为边界分隔的完整路径 token 出现在编译文本或任意 resident `on_demand` 源文档文本中；缺失 exit 1，错误信息给出条目 id 与路径（用于捕获安装根不匹配或孤立文档）。路径 token 两侧不得紧邻字母/数字/`.`/`_`/`/`/`\`/`-`。
- 编译输出 `# On-Demand Pointers` 仅为 resident 条目生成，每行输出 `- {id}: WHEN {triggers} -> Read {真实安装路径}{ - summary}`；安装路径使用完整可读路径，便于 bot 直接读取。无 resident 条目时不输出该节。

### 6.3 命令

CLI 入口（在仓库根目录执行，纯 Python 3.12 标准库）：`python3 extensions/bpc.manage/scripts/bpc_manage.py <cmd>`；完整示例见 README 的命令用法。

| 命令 | 作用 | 写入 |
|---|---|---|
| `validate-profile --profile FILE` | 只校验 `team_profile.json` Schema 与变量来源安全 | 不写、不联网 |
| `validate` | 静态校验 `team_profile.json`、manifest、片段元数据、锁定、override、`policy`、变量白名单、预算与已安装 `on_demand` 目标 | 不写、不联网 |
| `build --out FILE` | 编译常驻指令并确定性写入 `--out` 指定的文件（须在公开仓库之外，临时文件 + `fsync` + `os.replace` 原子写入），输出字符数、估算 token、`bundle_sha256` 与预算状态 | 只写 `--out` 指定文件 |
| `install-on-demand [--dry-run] [--prune] [--state-dir DIR]` | 编译后将 `on_demand` 文档原子安装到只读标准路径并校验；可选更新安装注册表并清理本 root+target 的已拥有孤儿文件 | 只写 `<install-root>/bpc.manage/on_demand/` 与（启用时）`<state-dir>/on_demand-registry.json` |
| `diff` | 只读对比：`--against FILE` 对比编译结果与本地快照；`--live` 对比编译结果与线上 Bot（读 `$CODYNC_HOME/codync.db` 与 `$CODYNC_HOME/token`）；`--left FILE --right FILE` 对比任意两份文件 | 只读 |
| `check-live` | 只读漂移检查：编译结果与线上 Bot 是否一致（读 `$CODYNC_HOME/codync.db` 与 `$CODYNC_HOME/token`） | 只读 |
| `apply` | 校验与预算通过后，把回滚快照写入状态目录（默认 `$CODYNC_HOME/bpc.manage/state`，可用 `--state-dir` 覆盖），仅通过宿主 `updateBot` 写入 `deploy.target`，并从宿主数据库回读校验 hash；`--dry-run` 不发请求、不写快照，但仍需可读 token 与可解析的线上目标 | 本地回滚快照 + 仅经 `updateBot` |
| `repair-mirrors [--apply]` | 编译并确认主 bot 线上描述已等于编译结果后，检查同一主 bot 的全部活跃群镜像；仅修复 `description` 漂移（先为每个镜像写回滚快照），非描述字段漂移/主 bot 未同步/畸形镜像在写入前 fail closed；默认 dry-run 不写不发；`--apply` 仅经 `updateBot` 更新镜像并回读与最终活跃镜像一致性校验 | 本地回滚快照 + 仅经 `updateBot` |
| `rollback --snapshot FILE` | 读取 `bpc.manage/rollback/v1` 快照的 `previous_description`，先原子写入记录当前描述的新快照，再仅经 `updateBot` 恢复目标 bot 并从宿主数据库回读校验 hash；`--dry-run` 不发请求、不写新快照 | 新回滚快照 + 仅经 `updateBot` |

`validate-profile`、`validate`、`build`、`install-on-demand`、`diff`、`check-live`、`apply`、`repair-mirrors` 均支持 `--codync-home`；`validate`/`build`/`install-on-demand`/`diff`/`check-live`/`apply`/`repair-mirrors` 支持 `--install-root` 与互斥的 `--strict-layers` / `--no-strict-layers`（默认自动；`diff --left/--right` 文件对比模式不编译，忽略该选项）。`install-on-demand` 另支持 `--state-dir` 与 `--prune`；`apply`/`rollback` 支持 `--state-dir` 与 `--dry-run`（`rollback` 的 `--snapshot` 必需）；`repair-mirrors` 支持 `--state-dir` 与 `--apply`（默认 dry-run）。路径解析失败（例如 symlink loop 的片段引用、`--local-root`、`--builtin-root`、`--out`、`--state-dir`、`--install-root`）按 exit 2 受控拒绝：打印 `bpc.manage: error:`，不打印 traceback，不写盘。

`rollback` 快照校验：快照缺失/不可读/非 UTF-8 exit 2；JSON 非对象、`schema != "bpc.manage/rollback/v1"`、缺少 `target`/`bot_id`/`previous_description`/`previous_sha256`、字段类型错误、`previous_sha256` 与实际内容不符、`previous_chars` 与实际长度不符 exit 1。当前描述已等于 `previous_description` 时返回 0 且不发请求/不写新快照。实际恢复写入前必须成功原子写入新快照；`updateBot` 失败 exit 2、回读不一致 exit 1，错误消息包含新快照路径；所有错误输出中的 token 替换为 `[REDACTED]`。

### 6.4 退出码语义

| 退出码 | 含义 | 示例 |
|---|---|---|
| `0` | 成功（允许告警） | 编译成功；仅触发 `warn_chars` 告警；`check-live` 一致；`apply`/`rollback` 成功 |
| `1` | 确定性校验失败或冲突 | Schema 不合法；未知/缺值变量；`manifest.company` 未在活动公司或 `companies[]` 中声明；成员 `company` 与 `manifest.company` 不一致；输入字符串含不可编码的 lone surrogate；缺少 front matter 必需 `id`；缺失必需角色或所选可选角色 lead 未配置；占比之和不为 100；`warn_chars` 大于 `max_chars`；超过 `max_chars`；未声明 override 的冲突；override 指向锁定目标/保留节/含保留节的整片段；锁定定义碰撞；悬空引用；`policy` 未锁定、引用节或与保留四节模板混用；保留节 `identity` 重复/未锁定/空正文；任何保留节贡献者空正文；片段声明编译器独占的 `on-demand-pointers` 节；`rule_id` 标记位置/格式非法、同一贡献重复 rule_id、核心反射或锁定红线规则冲突；重复归一化规则行；`--strict-layers` 命中禁止词或 H1 标题契约不符；`on_demand` id 重复、源文档编码非法、已安装目标缺失/可写/hash 漂移、非 resident 安装路径未被引用；注册表 JSON/schema/UTF-8 非法；`diff` 发现差异；`check-live` 发现漂移；`apply`/`rollback`/`repair-mirrors` 回读不一致或修复后仍漂移；`repair-mirrors` 主 bot 描述未同步或群镜像存在非描述字段漂移；`rollback`/`repair-mirrors` 前置条件不满足；`rollback` 快照不合法 |
| `2` | 不可判定（编译器不猜测，交人裁定） | front matter/节标记语法畸形或 `locked` 值非法；同一片段内重复节 id；同一 target 的冲突 override 声明；锁定元数据互相矛盾；路径解析失败（如 symlink loop）；`on_demand` 安装根无法确定/位于公开仓内/目标含符号链接或逃逸/源或目标不可读；注册表状态目录/文件为符号链接、非普通文件或不可读写；`--prune` 缺少可解析状态目录或候选路径逃逸/含符号链接/非普通文件；`repair-mirrors` 畸形群镜像或宿主 API 失败；`diff` 输入文件不可读；无法读取线上状态/宿主 token/数据库；宿主 API 失败；`rollback`/`repair-mirrors` 快照不可读/非 UTF-8；命令行用法错误 |

退出码 1 或 2 时不得写出产物或执行部署。

## 7. 角色模板

`templates/roles/` 下四套通用脱敏模板：`admin.md`、`lead.md`、`worker.md`、`lens.md`。每套模板只声明三个保留节（第四个 `# On-Demand Pointers` 由编译器生成）：

- `identity`（`locked: true`，`# Identity`）：单行密集身份注入，使用 `{{bot.name}}`、`{{role.title}}`、`{{role.kind}}`、`{{company.name}}`、`{{bot.governance_role}}`、`{{bot.capabilities}}`、`{{identity.anchor}}`。
- `core-reflexes`（`locked: false`，`# Core Reflexes (WHEN -> DO)`）：角色原型反射、模式感知治理范围条（`<role>.governance`）、共享公开收尾契约（`governance.closeout`）、原生 `send_message` 规则（`governance.send_message`）、多角色协作规则（`governance.collab`）、多标签收尾规则（`governance.last_tagged`）、共享校准命令边界（`governance.main_chat`）、Codync worktree 调度规则（`governance.worktree`，使用 `codync-diy wt open`/`wt close --project --bot --task`，禁止触碰主检出、克隆到 `/tmp` 或运行 `am worktree create`；lens 模板另追加只读复验提示：`Read-only review: --mode verify --ref <sha>.`）、反幻觉/汇报与交互模式；交互模式条固定为 `WHEN task -> DO {{interaction.mode}}; mix {{interaction.mix}}; else collaboration.`（带 `<role>.mode` 标记），避免把模式写成无条件命令。主群命令边界的 `>15s` 与短事实允许是校准后的行为边界，不依赖运行时计时；同一规则还包含群消息体量边界 `>500 chars/>1600 UTF-8 bytes` 与 `<=400 chars + path + sha256` 摘要要求。lead 模板另有 `lead.intake` 规则行（读取 `shared/inbox/LATEST.json`）；本地 override `governance.main_chat` 时必须保留该规则句。
- `hard-prohibitions`（`locked: true`，`# Hard Prohibitions (NEVER)`）：带 `rule_id` 标记的通用 NEVER 条目（仅经 host `updateBot` 部署、公开仓隐私、锁定/变量/冲突 fail closed、prompt 文本不是安全边界、区分观察与推断）；相同 rule_id 仅允许正文完全一致去重，禁止本地替换。
- 公开模板 `rule_id` 约定：`shared` 为 `prohibition.deploy` / `prohibition.locks` / `prohibition.prompt-boundary` 与 `governance.closeout` / `governance.send_message` / `governance.collab` / `governance.last_tagged` / `governance.main_chat` / `governance.worktree`；`admin` 为 `admin.config` / `admin.change` / `admin.governance` / `admin.mode`；`lead` 为 `lead.goal` / `lead.dispatch` / `lead.intake` / `lead.governance` / `lead.mode`；`worker` 为 `worker.task` / `worker.dispatch` / `worker.governance` / `worker.mode`；`lens` 为 `lens.review` / `lens.report` / `lens.governance` / `lens.mode`。

模板不含私人姓名、公司名、私人路径、退役工具名或真实 bot id；单模板加一个 `org-index` resident 指针的编译结果控制在 2000 字符以内（当前四套模板均不触发 `warn_chars=2000` 告警）。`role: "member"` 的模板选择完全由成员 `governance_role` 与 `capabilities` 驱动（见第 2 节绑定表）；若清单未显式包含内置角色模板，编译器自动前置默认模板。

**迁移说明**：内置模板已移除旧节地址 `identity-anchor`、`hard-red-lines`、`format-and-aesthetic-ruler`，改为保留四节契约（`identity`、`core-reflexes`、`hard-prohibitions` 与编译器生成的 `on-demand-pointers`）。针对旧节的 override 与 `manifest.policy` 不再适用于新模板（保留节存在时声明即 exit 1）。旧式自定义片段仍可用旧节 id 与旧 override/policy 行为，需要覆盖规则时请改用 Layer3 `on_demand` 文档（`resident: false` + resident `org-index`）。

## 8. 当前范围

- 当前交付规格、Schema（含两级组织模型、多公司选择、成员治理角色/能力标签、旧形状兼容、`on_demand.resident`）、四节角色模板与 `rule_id` 标记、治理模式与 scope 变量、占位符示例、纯标准库编译器 0.6.1 实现（`validate-profile` / `validate` / `build` / `install-on-demand` / `diff` / `check-live` / `apply` / `rollback` / `repair-mirrors`、三态 `--strict-layers` / `--no-strict-layers`、安装注册表与 `--prune`）、离线单测与变异测试；不引入第三方运行时依赖；不改 `outreach` 归档代码与 `blackboard` 现有行为。
- `team_profile.json` 到 `blackboard/team_bindings.json` 的投影、以及一致性联检，由仓库根入口 `codync-diy sync` / `codync-diy check` 实现（legacy `outreach` 投影已退役跳过）；根入口只通过子进程调用扩展脚本，不跨扩展 import。
- 示例文件中的组织名、机器名、角色名与目标均为占位符；真实部署数据永不进入公开仓库。
