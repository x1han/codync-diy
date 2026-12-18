# extensions/01-outreach

`outreach` 是运行在 Codync 宿主之外的 MCP 传输层扩展：一条路把工作单投进目标 bot 的私聊并自动回传结果，另一条路往群聊投触发语并唤醒一个成员。宿主二进制不被修改；扩展只读 SQLite 并调用 `127.0.0.1` 本地 API。

默认是**传输层解耦**的：不接受三段结构的约束（`strict_workorder: false` 时只需非空 `body`），不安装团队角色/写作规则，群触发与回群提示使用中性、可配置的文案模板。

完整说明（环境要求、权限模型、护栏阈值、`group_policy.json` schema 与模板占位符、live acceptance、排障与卸载）见本组件的 [USAGE.md](USAGE.md)。

## 文件

| 路径 | 作用 |
|---|---|
| `codync-outreach-mcp.py` | MCP stdio 服务器：6 个工具、宿主 API/DB 访问、preflight、环境变量解析（`CODYNC_HOME` / `CODYNC_PORT`）、策略 defaults/逐群覆盖 |
| `codync-outreach-deliver.py` | 回传定时器：带回标记的结果、超时心跳/卡死告警、中性回群提醒与升级 |
| `codync-outreach-workorder.py` | 通用 `body` / 严格三段校验、完成标记解析、默认中性简报/提示模板 |
| `codync-outreach-state.py` | 工单文件、文件锁、TTL 清理与状态目录 |
| `codync-outreach-room.py` | 群侧冷却/刷屏/成环/断路器/简报配额规则与 relay 前缀解析 |
| `mutation-outreach.py` | 变异测试（确认测试能抓住旧行为；53 个变异） |
| `templates/codync-outreach-skill.md` | 最小传输用法 skill，安装到 Antigravity CLI 技能目录 |
| `templates/codync-outreach-rules.md` | 最小通用传输规则（可选写入 bot 常驻指令） |
| `examples/team-rules-template.md` | 可选的脱敏团队角色/协作/写作规则参考；默认不安装 |
| `ops/install-codync-outreach-mcp.sh` | 安装脚本（脚本、最小规则与 skill、MCP 注册、systemd --user 定时器、测试与 preflight） |
| `tools/codync-set-instructions.py` | 把一段指令写入 bot 的 `description`（支持 `--dry-run` 与备份）；依赖宿主内部 `updateBot` API |
| `tests/test-outreach.py` | 单元测试、假宿主流程、工作单默认/严格模式、策略与模板测试、preflight 与环境变量测试 |
| `tests/test-installer-migration.sh` | 安装脚本旧版迁移测试（`5.0.0` 默认拒绝，`--allow-downgrade` 后安装 `1.0.0`；可在 Linux/CI 运行） |

## 安装

在 `codync-diy` 仓库根目录执行：

```bash
bash extensions/01-outreach/ops/install-codync-outreach-mcp.sh
```

可选环境变量：`CODYNC_HOME`（默认 `~/.codync`）、`CODYNC_PORT`（默认 `19222`）、`CODYNC_MCP_CONFIG`、`CODYNC_SKILL_DIR`、`PYTHON`（路径或 PATH 中的命令名）。旧版安装迁移（例如已安装记录为 `SERVER_VERSION = "5.0.0"`）使用 `--allow-downgrade`；`--help` 查看用法；不带参数时默认拒绝降级。升级、迁移与回滚细节见 [USAGE.md](USAGE.md)。

安装脚本会把 `codync-outreach-deliver.timer` 注册为 systemd --user 定时器（每 20 秒运行一次）。需要注销后继续运行时，确认已按需执行 `loginctl enable-linger "$USER"`。安装脚本只安装最小传输规则/技能，不安装写作规则或团队规则；卸载与回滚见 [USAGE.md](USAGE.md)。

## 验证

```bash
cd extensions/01-outreach
python3 tests/test-outreach.py codync-outreach-mcp.py codync-outreach-deliver.py
python3 mutation-outreach.py
python3 ~/.local/bin/codync-outreach-mcp.py --preflight
```

`--preflight` 检查 token、数据库表/列、可用 bot、`history` 与 `chatCall work_status`；全部通过返回 0，否则输出 `[FAIL]` 并返回 1。日常运行中修改任何规则、策略或模板后，请同时更新测试并跑 mutation harness。
