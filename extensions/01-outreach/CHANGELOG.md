# Changelog

## v1.0.0 — 2026-12-18

首个公开版本（仓库名 `codync-outreach`）。

- **Target host**: `codync-host 2.64.3`（Linux + systemd --user）；2026-12-18 live acceptance 已在隔离测试群通过 preflight、generic `reach` + marker return、`reach_self` group trigger、`speak_in_group`。测试 bot 使用 Claude Code 后端时通过 `claude mcp add -s local` 手动注册；安装脚本默认仍只写 Antigravity CLI 的 `mcp_config.json`。
- **首次导出** outreach 扩展的公开仓库：5 个 Python 核心模块（MCP 服务器、回传定时器、workorder、state、room）、最小传输模板、可选团队规则示例、安装脚本、`tools/` 下的常驻指令工具、测试套件、变异测试 harness、CI 与 registry 元数据。
- **传输层解耦**：
  - `strict_workorder` 默认 `false`：默认接受非空通用 `body`，同时兼容旧 `goal` / `context` / `acceptance`（原样接受，不做长度/结构门槛）；开启后旧的三段严格校验完全按原规则运行。job id 始终摘要实际使用的原始内容（`body` 或三段），不摘要裁剪后的文本。
  - 核心 `SKILL.md` 与 `templates/codync-outreach-rules.md` 精简为只包含工具、完成标记与传输护栏，不含团队角色、汇报层级或写作风格；写作/团队规则移到脱敏的 `examples/team-rules-template.md`，安装脚本不安装写作规则或团队规则。
  - 默认简报、回群提示、关闭提醒、回传尾巴、拒绝文案改为中性传输措辞；支持策略覆盖 `brief_template`、`closing_hint_template`、`closing_nudge_template`，占位符与默认值记录在 README。
  - 群触发前缀统一：系统触发 `[outreach]`，`speak_in_group` 转发 `[outreach · <name>]`（无来源 `[outreach]`）；旧 `【…转达】` 仅保留读取兼容。
- **策略配置**：`group_policy.json` 保持旧 `{"groups": {...}}` 兼容，新增顶层 `defaults` 与逐群覆盖，支持 `strict_workorder` 与三个文案模板；安装脚本首次创建带 `defaults.strict_workorder: false` 的文件。
- **新增 preflight**：`codync-outreach-mcp.py --preflight` 只读检查 token、数据库表/列、首个可用 bot、宿主 `history` 与 `chatCall work_status` API；不打印 token 内容，逐项输出 `[ok]`/`[FAIL]`，全通过返回 0，否则返回 1。
- **移除旧分支**：删除无 `shortId` 工单的长度/超时兜底逻辑与 `FALLBACK_HEADER`/`fallback_note` 兜底回传标题；每份派发工单必须有 8 位十六进制 `shortId`，只有末行带 `[OUTREACH_DONE:<shortId>]` 的回复才结案。
- **环境变量配置**：`CODYNC_HOME`（默认 `~/.codync`）与 `CODYNC_PORT`（默认 `19222`，校验 1..65535）替代硬编码路径与端口；安装脚本支持 `PYTHON`、`CODYNC_MCP_CONFIG`、`CODYNC_SKILL_DIR`，并把 home/port 写入非默认时的 MCP 注册 `env` 与 systemd service 环境。
- **布局与工具**：`codync-set-instructions.py` 位于 `extensions/01-outreach/tools/`，README 明确标注其依赖宿主内部 `updateBot` API；安装脚本仍位于 `ops/`。
- **安装脚本改进**：适配仓库目录布局，去掉旧部署路径与已退役清理块，检测并使用实际 Python 3 路径（`PYTHON` 支持路径或命令名），注册 MCP 时写入真实 Python 路径，安装最小传输规则与 skill，末尾运行非致命 preflight；宿主尚未就绪（无 `codync.db`/token）时 stdio 冒烟跳过身份拒绝对照、preflight 报告失败但不阻断安装，干净机器也能完成安装；新增 `--allow-downgrade`（旧版迁移，例如 `5.0.0` -> `1.0.0`）与 `--help`，默认仍拒绝降级；新增可独立运行的 `tests/test-installer-migration.sh`（含无宿主干净安装场景）并在 CI 执行；stdio 冒烟覆盖全部 6 个工具。
- **脱敏与文案统一**：清理内部名称、路径、群组/事件引用与个人示例；CI 卫生门在运行时解码禁用词模式并扫描整个仓库（含 `.github`，仅跳过 `.git` 与 `__pycache__`），覆盖内部账号/路径、禁用示例名与旧仓库名。
- **测试与变异测试**：更新 R5 断言（无标记/无 shortId 永不结案、无兜底标题），新增 preflight（含非 UTF-8 token 与 CLI 路径）、环境变量覆盖、通用/严格工作单、策略 defaults/逐群覆盖与直接派发覆盖、模板占位符/损坏回退/前缀后截断、默认关闭提醒 `message=`、shortId 守卫、群前缀、安装脚本旧版迁移测试；更新 mutation harness 锚点，53 个变异全部被测试抓住。
- **许可**：MIT（Copyright (c) 2026 codync-outreach contributors）。
