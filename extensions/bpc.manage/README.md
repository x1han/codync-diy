# bpc.manage

**Status: Spec v1 / compiler implemented** — 编译器、离线单测与变异测试已实现，并已接入 `registry.json`、`compatibility.json` 与 CI。`team_profile.json` 当前仍仅由 `bpc.manage` 自身使用；与 `outreach` / `blackboard` 共享该配置是计划中的能力，尚未实现（not yet implemented）。

本 README 面向维护 Codync bot 常驻指令的管理员与扩展开发者，用于了解 `bpc.manage` 的定位、输入模型、设计原则、目录结构与命令用法。

`bpc.manage` 是 Codync 的**常驻指令与规则编译器**：把组织配置 `team_profile.json`、每个 bot 的清单（manifest）与 md 片段，编译成每个 bot 的常驻指令，并通过宿主 `updateBot` 下发。它直接放在 `extensions/bpc.manage/`，与 [`outreach`](../outreach/README.md)、[`blackboard`](../blackboard/README.md) 并列。

## 物理分离与公开仓边界

- 工具与私人内容 100% 物理分离：公开仓只放规格、Schema、通用模板、占位符示例与编译器代码。
- 公开仓零私人信息：真实公司名、角色人名、内部路径、真实 bot id 与部署数据只存在于私人部署配置目录，永不提交。
- CI sanitization gate 用固定禁止词表扫描全仓；新增文件仍不得出现内部名称、公司名、角色人名、内部路径或真实 bot id，词表未覆盖的内容依赖人工评审。
- 编译器拒绝把 `build --out` 与回滚状态目录写入公开仓目录树；编译产物与回滚快照均只写到公开仓之外的本地/私人目录。
- `bpc.manage` 的输入是 `team_profile.json`（`admin`、可选 `lead`、`workers` 映射、`lenses` 映射），当前仅由 `bpc.manage` 自身使用。

## 当前策略

- **精简编译内联**：建议常驻 1500–2200 字符；`warn_chars = 2200`、`max_chars = 3800` 硬上限，为宿主 `updateBot` 的 4000 字符限制留余量；编译同时输出字符数与估算 token（`ceil(chars / 4)`）。
- **深层按需指针**：深层流程/清单放到 `on_demand` 的 md/Skill 指针，由触发词按需加载，不内联进常驻指令；指针清单以紧凑小节输出。
- **只走 updateBot**：`apply` 仅调用宿主公开 `POST /api/updateBot`；严禁绕过 `updateBot` 调用私有 API，也不直接写宿主 SQLite。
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
| [`SPEC.md`](SPEC.md) | 规范正文：变量注入、红线锁定、预算、命令与退出码语义 |
| [`scripts/bpc_manage.py`](scripts/bpc_manage.py) | 纯标准库编译器入口（`validate` / `build` / `diff` / `check-live` / `apply`） |
| [`schema/manifest.schema.json`](schema/manifest.schema.json) | 每个 bot 的清单极简 Schema（`bpc.manage/v1`） |
| [`schema/team_profile.schema.json`](schema/team_profile.schema.json) | 泛化组织配置 `team_profile.json` Schema（`bpc.manage/v1`） |
| [`templates/roles/`](templates/roles/) | 4 套通用脱敏角色模板：`admin.md` / `lead.md` / `worker.md` / `lens.md` |
| [`examples/team_profile.example.json`](examples/team_profile.example.json) | 组织配置占位符示例 |
| [`examples/manifest.example.json`](examples/manifest.example.json) | 每个 bot 的清单占位符示例 |
| [`tests/test_bpc_manage.py`](tests/test_bpc_manage.py) | 离线单测（纯标准库，使用本地假 HTTP 宿主与临时 SQLite） |
| [`tests/mutation-bpc-manage.py`](tests/mutation-bpc-manage.py) | 变异测试脚本（每个种子故障都必须让对应测试失败） |

## 命令用法

所有命令只依赖 Python 3.12 标准库。`--local-root` 默认为 manifest 文件所在目录（私人部署配置目录），`--builtin-root` 默认为 `extensions/bpc.manage/`。

```bash
# 静态校验（不写、不联网）
python3 extensions/bpc.manage/scripts/bpc_manage.py validate \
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
```

- `build` 输出 `chars`、`estimated_tokens`（`ceil(chars / 4)`）、`bundle_sha256`（UTF-8 编译文本的 SHA-256）与 `budget`（`ok` / `warn`）。`chars` 是实际写入的编译文本字符数（含末尾单个 LF）。同输入同字节、同 hash。超过 `max_chars` 返回 exit 1 且不写产物；超过 `warn_chars` 仅告警并返回 0。随仓示例 `examples/manifest.example.json` 含 `on_demand` 指针（指针清单计入常驻字符数），按示例值编译为 2336 字符，超过默认 `warn_chars = 2200`：按上述示例命令运行会输出 `WARNING` 且 `budget=warn`，仍返回 0。
- `diff`：一致返回 0；有差异返回 1（打印 unified diff 与增删行数摘要）；文件不可读或参数不合法返回 2。三种只读模式：`--against FILE` 对比编译结果与本地快照；`--live` 对比编译结果与线上 Bot；`--left FILE --right FILE` 对比任意两份文件。
- `check-live`：一致返回 0；漂移返回 1；无法判定（缺 token、数据库不可读、目标不存在/歧义/已删除等）返回 2。输出 `target`、`bot_id`、长度与 SHA-256（match 行含 `chars` 与 `sha256`；drift 行含 `expected_*` 与 `live_*`），不打印 token 或凭据。
- `apply`：先执行完整校验与预算检查（硬上限 3800 字符）；目标与线上一致时返回 0 且不发请求。
- `apply --dry-run`：不发请求、不写快照，但仍需可读 token、合法 `CODYNC_PORT` 与可解析的线上目标（先解析线上状态才能判断是否一致或展示计划变更）。
- `apply` 实际写入前把 `previous_description` 与前后 hash 以临时文件 + `fsync` + `os.replace` 原子写入状态目录（文件权限 `0600`，默认 `$CODYNC_HOME/bpc.manage/state`，可用 `--state-dir` 覆盖），随后只调用 `POST http://127.0.0.1:$CODYNC_PORT/api/updateBot`（默认端口 19222，禁用环境代理与重定向），写后从宿主数据库回读校验 hash：不一致返回 1，数据库不可读/记录缺失/配置畸形返回 2（不回退信任 API 响应）。
- `--codync-home` 可在 `diff`、`check-live`、`apply` 中覆盖 `$CODYNC_HOME`；宿主环境变量 `CODYNC_HOME`（默认 `~/.codync`）、`CODYNC_PORT`（默认 `19222`，取值 1–65535）。

### 退出码

| 退出码 | 含义 |
|---|---|
| `0` | 成功（允许 `warn_chars` 告警） |
| `1` | 确定性校验失败或冲突：Schema 不合法、未知/缺值变量、输入字符串含不可编码的 lone surrogate、缺少 front matter 必需 `id`、缺少角色绑定或 lead 未配置、占比之和不为 100、`warn_chars` 大于 `max_chars`、未声明 override 的重复地址、override 指向锁定目标或包含锁定内容、悬空引用、超过 `max_chars`、`diff` 发现差异、`check-live` 漂移、`apply` 回读不一致 |
| `2` | 不可判定或用法/状态错误：front matter/节标记语法畸形、非法 `locked` 值、同片段重复节 id、冲突 override 声明、锁定元数据互相矛盾、路径解析失败（如 symlink loop）、输出/状态目录不可写、无法读取输入文件或线上状态/宿主 token/数据库、宿主 API 失败、用法错误 |

### 实现补充约定（与 SPEC 一致）

- 每个片段必须带 front matter `id`；带 `role` 的片段必须与 `manifest.role` 一致（例如 `worker` 清单不能包含 `lead.md` 模板）。
- 片段元数据、变量来源值、`on_demand` 指针文本中出现 `{{` 或 `}}` 一律 fail closed（exit 1）。
- `includes` 越靠前层级越高；任何地址出现多个定义时，只要任一有效定义为 `locked: true` 即 exit 1；非锁定重复地址必须由匹配的 override 显式声明，否则 exit 1。
- `interaction_mode` 按字段逐级取值（`manifest` > 角色条目 > Schema 默认 `x-as-a-service` / `80/15/5`）；`mix` 的三个占比键也按键逐级覆盖，解析后的三档占比总和必须为 100（否则 exit 1）。
- override 内容替换目标地址在编译输出中的首次出现（重复定义的后续出现被抑制），不作为新地址加入地址空间；替换片段自身声明的地址不得与已包含地址（目标本身除外）或其他替换片段冲突，也不得重定义任何锁定 id，否则 exit 1。`target` 为整片段时，若该片段含任何锁定节则拒绝（exit 1），避免整片段替换删除锁定红线。
- 代码块（fenced code）内的 `#` 标题与节标记按正文处理，不参与节边界与元数据解析。
- `on_demand` 引用的文件在 `validate` 阶段只校验引用语法与路径安全，不要求深层文档存在。
- 路径解析失败（例如 symlink loop 的片段引用、`--local-root`、`--builtin-root`、`--out`、`--state-dir`）按 exit 2 受控拒绝：打印 `bpc.manage: error:`，不打印 traceback、不写盘。
- JSON 输入字符串必须可编码为 UTF-8；lone surrogate（如 `\ud800`）在 `validate` 与 `build` 阶段一致以 exit 1 受控拒绝，不打印 traceback、不写产物。
- 退出码 1 或 2 时不写出编译产物、不回读部署、不覆盖已有产物。

## 测试与验证

```bash
python3 -m unittest discover -s extensions/bpc.manage/tests -v
python3 extensions/bpc.manage/tests/mutation-bpc-manage.py
```

单测全部离线运行：校验/编译/对比在临时目录进行；`check-live` 与 `apply` 使用临时 `CODYNC_HOME`、临时 SQLite 与本地 `127.0.0.1` 假 HTTP 宿主，不触碰任何真实线上 Bot 或真实凭据。

## 当前范围

已交付规格、Schema、角色模板、示例、纯标准库编译器、离线单测与变异测试；不引入第三方运行时依赖；不改 `outreach` / `blackboard` 现有行为；`team_profile.json` 与 `outreach` / `blackboard` 共享仍属未来计划。
