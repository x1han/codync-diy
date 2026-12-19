# bpc.manage Spec v1

**Status: Spec v1 / compiler implemented.** 本文件是 `bpc.manage` 常驻指令与规则编译器的规范；编译器入口为 `scripts/bpc_manage.py`，离线单测与变异测试位于 `tests/`。

## 1. 命名与范围

- 扩展名、目录名、文档标题统一为 `bpc.manage`；目录是 `extensions/bpc.manage/`，与 `extensions/outreach/`、`extensions/blackboard/` 并列。
- 文档 schema 标识统一为 `bpc.manage/v1`，出现在 `team_profile.json` 与每个 bot 的清单（manifest）的 `schema` 字段中。
- 工具与私人内容 100% 物理分离：公开仓库只放规格、Schema、通用脱敏模板与占位符示例；真实组织名、角色人名、私人路径、真实 bot id、部署数据只存在于公开仓库之外的私人部署配置目录，永不提交。
- 公开仓库受 CI sanitization gate 扫描；门禁使用固定禁止词表拦截已知内部名称，不能覆盖通用公司名、内部路径或真实 bot id，其余内容依赖人工评审。

## 2. 输入模型

`bpc.manage` 的输入是 `team_profile.json`，再加每个 bot 的清单和 md 片段。`team_profile.json` 当前仅由 `bpc.manage` 自身使用；计划与 `outreach` / `blackboard` 共享该配置，但尚未实现（not yet implemented）：

1. **`team_profile.json`**（`schema/team_profile.schema.json`）：泛化组织配置。
   - `company`：`{ id, name }`，组织标识；可选 `description` 备注（不注入指令）。
   - `admin`：必需，单一 admin 角色条目。
   - `lead`：可选，单一 lead 角色条目；缺省时 `team_profile` 本身仍然合法。
   - `workers`：必需映射，键为 worker bot key，值为角色条目。
   - `lenses`：映射，键为 lens key，值为角色条目（可为空对象）。
   - 角色条目包含 `name`、`title`、`identity_anchor`，可选 `interaction_mode` 与 `notes`。
2. **每个 bot 的清单**（`schema/manifest.schema.json`）：`schema`、`id`、`company`、`role`、`interaction_mode`、`includes`、`on_demand`、`overrides`、`budget`、`deploy`。
3. **md 片段与节**：角色模板或部署方片段，可带片段级 front matter 和节级锁定标记（见第 4、5 节）。

两份 Schema 均重复定义了 `slug` 与 `interactionMode` 两个 `$defs`，修改时须保持同步。

角色绑定规则：

| `manifest.role` | 选中的 `team_profile` 条目 | 缺失时行为 |
|---|---|---|
| `admin` | `team_profile.admin` | `team_profile.admin` 必需；缺失是 Schema/校验错误 exit 1 |
| `lead` | `team_profile.lead` | 可选角色；缺省时清单校验失败 exit 1，不合成替身 |
| `worker` | `team_profile.workers[manifest.id]` | 映射键缺失或公司不匹配 exit 1 |
| `lens` | `team_profile.lenses[manifest.id]` | 映射键缺失或公司不匹配 exit 1 |

`manifest.company` 必须等于 `team_profile.company.id`，否则 exit 1。

## 3. 变量注入规范

### 3.1 语法与白名单

变量写成 `{{variable.path}}`（花括号内两侧允许空白）。只允许以下 10 个变量，均为纯文本替换：

| 变量 | 来源 | 说明 |
|---|---|---|
| `company.id` | `team_profile.company.id` | 组织标识键 |
| `company.name` | `team_profile.company.name` | 组织显示名 |
| `bot.id` | `manifest.id` | 当前 bot 清单键 |
| `bot.name` | 解析出的角色条目 `name` | bot 显示名 |
| `role.kind` | `manifest.role` | `admin` / `lead` / `worker` / `lens` |
| `role.key` | 单例角色为 `admin` / `lead`；worker/lens 为 `manifest.id` | 角色映射键 |
| `role.title` | 角色条目 `title` | 角色头衔 |
| `identity.anchor` | 角色条目 `identity_anchor` | Identity Anchor 正文 |
| `interaction.mode` | 解析后的交互模式默认值 | 见 3.2 |
| `interaction.mix` | 解析后的三档占比 | 渲染为 `x-as-a-service 80% / collaboration 15% / facilitating 5%`（按实际数值） |

### 3.2 自动注入规则

- **Identity Anchor 自动注入**：角色模板的 `identity-anchor` 节标记为 `locked: true`，正文含固定文字与白名单变量占位符，不得写死身份值；编译器从 `team_profile.json` 对应角色条目自动注入 `{{bot.name}}`、`{{role.title}}`、`{{company.name}}`、`{{identity.anchor}}` 等。清单与下层片段不得重写已锁定的 Identity Anchor 节。
- **交互模式自动注入**：按字段逐级取值，优先级 `manifest.interaction_mode` > 角色条目 `interaction_mode` > Schema 默认值。默认 `default = "x-as-a-service"`；默认占比 `x_as_a_service=80`、`collaboration=15`、`facilitating=5`。解析后的三档占比之和必须为 100，否则 exit 1。`{{interaction.mode}}` 注入默认模式名，`{{interaction.mix}}` 注入渲染后的占比字符串。
- 替换为**单遍扫描**：变量值写入后不再被当作模板二次展开；来源值中出现 `{{` 或 `}}` 时在校验阶段拒绝，exit 1。

### 3.3 缺失可选角色（如 `lead`）时的行为

- `team_profile.lead` 缺失时 `team_profile.json` 仍然合法；`admin`、`workers`、`lenses` 不受影响。
- 编译器**不合成** lead 身份、不回退到 admin 或其他角色。
- 任何 `role: "lead"` 的 manifest 校验失败，exit 1，诊断说明“可选角色 lead 未配置”。
- 变量白名单不包含任何 `lead.*` 变量；出现此类引用按未知变量处理，fail closed exit 1。
- 只有 `role: "lead"` 且 `team_profile.lead` 存在时，`lead.md` 模板才参与编译。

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

## 6. 预算、编译输出与命令

### 6.1 预算与当前策略

- 当前策略 = **精简编译内联 + 深层模式按需指针**：
  - 常驻编译内联建议 1500–2200 字符；`warn_chars = 2200`（超过只告警，exit 0）；`max_chars = 3800` 为硬上限（超过 exit 1）。
  - 3800 字符硬上限为宿主 `updateBot` 的 4000 字符限制留出余量；`warn_chars` 不得大于 `max_chars`（违例 exit 1）。
  - 编译器同时输出 `chars` 与估算 token：`estimated_tokens = ceil(chars / 4)`（粗略估算，不声称精确分词）。
- 深层内容只放 `on_demand` 指针（trigger 词 + `builtin:` / `local:` 引用），不内联进常驻指令。
- 必须删除与宿主 MCP Tool Schema 重复的操作手册：工具参数以宿主 MCP Tool Schema 为唯一来源，模板只保留极简清单与指针。
- 部署只允许走宿主 `updateBot`；严禁绕过 `updateBot` 直接调用私有 API。

### 6.2 命令

CLI 入口（在仓库根目录执行，纯 Python 3.12 标准库）：`python3 extensions/bpc.manage/scripts/bpc_manage.py <cmd>`；完整示例见 README 的命令用法。

| 命令 | 作用 | 写入 |
|---|---|---|
| `validate` | 静态校验 `team_profile.json`、manifest、片段元数据、锁定、override、变量白名单与预算 | 不写、不联网 |
| `build --out FILE` | 编译常驻指令并确定性写入 `--out` 指定的文件（须在公开仓库之外，临时文件 + `fsync` + `os.replace` 原子写入），输出字符数、估算 token、`bundle_sha256` 与预算状态 | 只写 `--out` 指定文件 |
| `diff` | 只读对比：`--against FILE` 对比编译结果与本地快照；`--live` 对比编译结果与线上 Bot（读 `$CODYNC_HOME/codync.db` 与 `$CODYNC_HOME/token`）；`--left FILE --right FILE` 对比任意两份文件 | 只读 |
| `check-live` | 只读漂移检查：编译结果与线上 Bot 是否一致（读 `$CODYNC_HOME/codync.db` 与 `$CODYNC_HOME/token`） | 只读 |
| `apply` | 校验与预算通过后，把回滚快照写入状态目录（默认 `$CODYNC_HOME/bpc.manage/state`，可用 `--state-dir` 覆盖），仅通过宿主 `updateBot` 写入 `deploy.target`，并从宿主数据库回读校验 hash；`--dry-run` 不发请求、不写快照，但仍需可读 token 与可解析的线上目标 | 本地回滚快照 + 仅经 `updateBot` |

`diff --live`、`check-live` 与 `apply` 支持 `--codync-home` 覆盖 `$CODYNC_HOME`（默认 `~/.codync`）；`apply` 另支持 `--state-dir` 与 `--dry-run`。路径解析失败（例如 symlink loop 的片段引用、`--local-root`、`--builtin-root`、`--out`、`--state-dir`）按 exit 2 受控拒绝：打印 `bpc.manage: error:`，不打印 traceback，不写盘。

### 6.3 退出码语义

| 退出码 | 含义 | 示例 |
|---|---|---|
| `0` | 成功（允许告警） | 编译成功；仅触发 `warn_chars` 告警；`check-live` 一致 |
| `1` | 确定性校验失败或冲突 | Schema 不合法；未知/缺值变量；输入字符串含不可编码的 lone surrogate；缺少 front matter 必需 `id`；缺失必需角色或所选可选角色 lead 未配置；占比之和不为 100；`warn_chars` 大于 `max_chars`；超过 `max_chars`；未声明 override 的冲突；override 指向锁定目标；锁定定义碰撞；悬空引用；`diff` 发现差异；`check-live` 发现漂移；`apply` 回读不一致 |
| `2` | 不可判定（编译器不猜测，交人裁定） | front matter/节标记语法畸形或 `locked` 值非法；同一片段内重复节 id；同一 target 的冲突 override 声明；锁定元数据互相矛盾；路径解析失败（如 symlink loop）；`diff` 输入文件不可读；无法读取线上状态/宿主 token/数据库；宿主 API 失败；命令行用法错误 |

退出码 1 或 2 时不得写出产物或执行部署。

## 7. 角色模板

`templates/roles/` 下四套通用脱敏模板：`admin.md`、`lead.md`、`worker.md`、`lens.md`。它们只含通用职责、交互模式默认值、清单式触发词/指针、锁定的 Identity Anchor 与 Hard red lines，以及格式/审美标尺；不含私人姓名、公司名、路径或真实 bot id。各模板默认交互模式：

- `admin.md`：X-as-a-Service（策略/部署/回滚规划用限时 Collaboration；帮助定义配置用 Facilitating）。
- `lead.md`：默认模式来自 profile/manifest（Schema 默认 X-as-a-Service，80/15/5）；限时 Collaboration 用于有界计划、拆解与冲突处理，计划达成后回到 X-as-a-Service；帮助他人形成自己的决定用 Facilitating。
- `worker.md`：X-as-a-Service（仅在被明确开启限时问题窗口时用 Collaboration）。
- `lens.md`：X-as-a-Service（独立评审；被要求时用限时 Collaboration 讨论；Facilitating 仅用于帮助对方形成自己的问题）。

## 8. 当前范围

- 当前交付规格、Schema、角色模板、示例与纯标准库编译器实现（`validate` / `build` / `diff` / `check-live` / `apply`）、离线单测与变异测试；不引入第三方运行时依赖；不改 `outreach` / `blackboard` 现有行为。
- 示例文件中的组织名、机器名、角色名与目标均为占位符；真实部署数据永不进入公开仓库。
