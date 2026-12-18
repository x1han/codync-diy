# 02-blackboard

`02-blackboard` 是 codync-diy 的 L7 协作执行层扩展（0.1.0）：基于共享黑板与确定性门禁的 Agent 开发协作状态机。它用结构化工件、确定性门禁、独立复验和人类升级流程，把开发任务变成可验证的交付过程。

## 适用范围（opt-in）

- 面向中大型、高可靠要求的开发任务，不是所有小任务的默认方案；小任务直接执行即可。
- 与 `01-outreach` 解耦，独立可用；需要通知人类时可选通过 `adapters/` 接入。

## 隔离说明

- 隔离是面向内部可信环境的协作式隔离，用于防止上下文与提示污染。
- 协调器是唯一写黑板进程，门禁在 `git archive` 干净树中执行，复验沙箱不含 `.git` 与黑板状态。
- 不提供容器或操作系统级强制隔离，不用于对抗恶意代码或敌意环境。

## 文档与结构

- `core/`：状态机、校验、门禁执行器与协调器；规格见 `core/board-state-machine-spec.md`
- `schema/`：Spec / Artifact / Verdict 契约；`adapters/`：CLI 与通知适配器
- `benchmarks/`：双仓对照基准工具；`profiles/`：协作 profile
- 运行测试：`python3 -m unittest discover -s extensions/02-blackboard/tests`
- 版本记录见 [CHANGELOG.md](CHANGELOG.md)；仓库总览、分层关系与兼容信息见[根 README](../../README.md)
