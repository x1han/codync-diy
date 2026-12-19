# bpc.manage

**Status: Spec v1 / compiler pending** — 本目录当前只包含规格、JSON Schema、通用脱敏角色模板与占位符示例；编译器与自动化测试尚未实现，不承诺任何已实现能力。

本 README 面向维护 Codync bot 常驻指令的管理员与扩展开发者，用于了解 `bpc.manage` 的定位、输入模型、设计原则、目录结构与计划命令。

`bpc.manage` 是 Codync 的**常驻指令与规则编译器**：把组织配置 `team_profile.json`、每个 bot 的清单（manifest）与 md 片段，编译成每个 bot 的常驻指令，并通过宿主 `updateBot` 下发。它直接放在 `extensions/bpc.manage/`，与 [`outreach`](../outreach/README.md)、[`blackboard`](../blackboard/README.md) 并列。

## 物理分离与公开仓边界

- 工具与私人内容 100% 物理分离：公开仓只放规格、Schema、通用模板与占位符示例。
- 公开仓零私人信息：真实公司名、角色人名、内部路径、真实 bot id 与部署数据只存在于私人部署配置目录，永不提交。
- CI sanitization gate 用固定禁止词表扫描全仓；新增文件仍不得出现内部名称、公司名、角色人名、内部路径或真实 bot id，词表未覆盖的内容依赖人工评审。
- `bpc.manage` 的输入是 `team_profile.json`（`admin`、可选 `lead`、`workers` 映射、`lenses` 映射），当前仅由 `bpc.manage` 自身使用。与 `outreach` / `blackboard` 共享该配置是计划中的能力，尚未实现（not yet implemented）。

## 当前策略

- **精简编译内联**：建议常驻 1500–2200 字符；`warn_chars = 2200`、`max_chars = 3800` 硬上限，为宿主 `updateBot` 的 4000 字符限制留余量；编译同时输出字符数与估算 token（`ceil(chars / 4)`）。
- **深层按需指针**：深层流程/清单放到 `on_demand` 的 md/Skill 指针，由触发词按需加载，不内联进常驻指令。
- **只走 updateBot**：严禁绕过 `updateBot` 调用私有 API。
- **删掉重复操作手册**：工具参数以宿主 MCP Tool Schema 为唯一来源，常驻模板不重复 Tool Schema。

## 6 项设计原则

1. **显式交互模式分级**：默认 X-as-a-Service 约 80%、限时 Collaboration 约 15%、Facilitating 约 5%；在角色条目、清单与模板里显式声明默认模式与占比。
2. **极简清单 + 渐进式披露**：常驻内容只留清单式触发词与指针；深层内容按需加载；不与 Tool Schema 重复。
3. **独立质疑与外部判据**：按外部标准与证据验收，不靠自评；lens 独立质疑，区分观察、推断与建议。
4. **人格与执行信任域分离**：模板只承载身份锚定与格式；硬红线由已配置的扩展代码拦截，prompt 文本不是安全边界。
5. **格式/审美标尺替代人格扮演**：不写表演性人格独白；只保留结论先行、简短直白、无营销腔的格式标尺。
6. **降低额外认知负荷**：使用单一 `team_profile.json` 作为 `bpc.manage` 输入；变量白名单自动注入、未知变量 fail closed；`locked: true` 红线锁定；层级、预算与退出码确定可预期。

## 目录

| 路径 | 内容 |
|---|---|
| [`SPEC.md`](SPEC.md) | 规范正文：变量注入、红线锁定、预算、计划命令与退出码语义 |
| [`schema/manifest.schema.json`](schema/manifest.schema.json) | 每个 bot 的清单极简 Schema（`bpc.manage/v1`） |
| [`schema/team_profile.schema.json`](schema/team_profile.schema.json) | 泛化组织配置 `team_profile.json` Schema（`bpc.manage/v1`） |
| [`templates/roles/`](templates/roles/) | 4 套通用脱敏角色模板：`admin.md` / `lead.md` / `worker.md` / `lens.md` |
| [`examples/team_profile.example.json`](examples/team_profile.example.json) | 组织配置占位符示例 |
| [`examples/manifest.example.json`](examples/manifest.example.json) | 每个 bot 的清单占位符示例 |

## 计划命令

| 命令 | 作用 |
|---|---|
| `bpc.manage validate` | 静态校验组织配置、清单、片段元数据、锁定规则、变量白名单与预算 |
| `bpc.manage build` | 编译常驻指令到本地产物，输出字符数、估算 token 与预算状态 |
| `bpc.manage diff` | 展示编译结果与线上指令（或本地快照）的 unified diff |
| `bpc.manage check-live` | 只读检查线上指令与编译结果是否一致（漂移门禁） |
| `bpc.manage apply` | 校验通过后仅通过宿主 `updateBot` 下发到 `deploy.target` |

退出码：`0` 成功（允许告警）；`1` 确定性冲突/校验失败（含未声明 override 的冲突、覆盖锁定目标、未知变量、超出 `max_chars`）；`2` 不可判定（畸形元数据、冲突 override 声明、无法判断线上状态等）。详见 [SPEC.md](SPEC.md#63-退出码语义)。

## 当前范围

当前只落 `extensions/bpc.manage/` 下的规格与模板：不写编译器生产代码/测试、不引入第三方依赖；除为避免内部名称泄露而更新 CI 脱敏禁止词表外，不改根 `registry.json` / 安装脚本 / 其他 extensions。
