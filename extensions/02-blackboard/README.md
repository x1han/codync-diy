# agent-blackboard

> **Component location**: this is the `extensions/02-blackboard` component inside the [x1han/codync-diy](https://github.com/x1han/codync-diy) monorepo (folded in from the former standalone `agent-blackboard` repo). Paths below are relative to this component directory; whole-stack installation and compatibility metadata live at the `codync-diy` repo root.

基于**共享黑板 + 确定性门禁**的高吞吐 Agent 协作协议。目标是把 Agent 之间的协作从“聊天传话 + 定时轮询 + 模型互相客套”改成“结构化工件句柄 + 进程退出码事件驱动 + 单协调器 + 临时隔离 Subagent”。

本组件与 outreach 扩展 `extensions/01-outreach`（L4/L5 传输层）**零源码共享**；需要通知人类时只通过 `adapters/` 下的极薄接口注入。

## 当前状态（v0.1.0，规格 v3，MVP 已实现）

- **数据契约（JSON Schema Draft 2020-12）**
  - `schema/spec.schema.json`（1.1.0）— `Spec`：目标、冻结边界、只读 Git 基线、可机验验收命令、最大失败轮次、可选单层 `parent_task_id` / `child_task_ids`
  - `schema/artifact.schema.json`（1.0.0）— `Handoff Artifact`：branch、commit SHA、base commit、changed files、摘要句柄、附件句柄
  - `schema/verdict.schema.json`（1.0.0）— `Verdict`：机械门禁/独立复验的三值结论（`0=PASS / 1=BLOCK / 2=UNDECIDABLE`）
  - `core/schemas/state.schema.json`（1.0.0）— 任务 State 快照（21 个字段全部必填）
  - `core/schemas/history-event.schema.json`（1.0.0）— `history.jsonl` 单行事件（哈希链 + 内嵌 State）
- **状态机规格**：`core/board-state-machine-spec.md`（v3），统一使用 `failed_rounds`
  - 状态严格限定：`SPEC_READY → IN_PROGRESS → GATE_CHECKING → VERIFYING → DONE | BLOCKED_FOR_HUMAN`
  - 失败打回重试与熔断：Gate/Verify `exit 1` 计入 `failed_rounds`；达到 `max_failed_rounds`（默认 2）机械熔断转 `BLOCKED_FOR_HUMAN`；`exit 2` 直接交人类
  - 单层父子任务：`parent_task_id` / `child_task_ids` 互斥且不可变；dispatcher 并行驱动子任务，全部 `DONE` 后 core git fan-in merge（仅单仓库共享 `repo_root/base_commit`），父任务再走 Gate/Verify；子任务 `BLOCKED_FOR_HUMAN` 通过 `CHILD_BLOCKED` 幂等阻断父任务
  - 文件系统单一事实源：`history.jsonl` 为权威（SHA-256 哈希链、撕裂尾行恢复、`state.json` 可重建）；Artifact/Verdict/Spec 写入规范化 JSON 并校验哈希
  - 人类通知：仅 `DONE` / `BLOCKED_FOR_HUMAN` 各至多一次 ≤150 code point 中性简报；`notification.pending` 跨重启保留，`mark_notified` 幂等确认
  - 隔离信任声明：MVP 是进程/文件系统布局信任边界（协调器是唯一写黑板进程，门禁在 `git archive` 干净树执行，复验沙箱无 `.git`/黑板/开发者自述），不声称容器/OS 级强制隔离

## 实现结构

```text
extensions/02-blackboard/
├── schema/                      # Spec / Artifact / Verdict 契约
├── core/
│   ├── board-state-machine-spec.md   # v3 规格
│   ├── schemas/                 # state.schema.json / history-event.schema.json
│   ├── errors.py                # BoardError/ValidationError/InvalidTransition/IntegrityError/LockTimeout
│   ├── validation.py            # 严格 stdlib 校验器、路径/glob/聚合一致性
│   ├── brief.py                 # format_brief（≤150 code point）
│   ├── circuit_breaker.py       # decide(failed_rounds, max_failed_rounds)
│   ├── board.py                 # 状态机、锁、原子写、哈希链历史、恢复、父子传播
│   ├── gate_runner.py           # 基线校验、干净树、冻结边界、验收命令、Gate Verdict
│   └── dispatcher.py            # 单协调器循环、隔离复验沙箱、并行子任务、fan-in merge、通知投递
├── adapters/
│   ├── base.py                  # BaseAdapter / DeliveryUncertain
│   ├── cli_adapter.py           # JSON stdin/stdout CLI 子进程适配器 + outbox
│   └── codync_outreach_adapter.py  # 可选通知适配器 + 至多一次账本（与 outreach 零源码共享）
├── benchmarks/                  # 双仓对照基准：seed_repos / claude_worker / board_arm / run_dual_repo
├── profiles/rd-team.yaml        # RD 团队协作 profile
└── tests/                       # unittest + mutation 测试（由 codync-diy 根 CI 运行）
```

运行时仅依赖 Python 3 标准库；测试可选用 `jsonschema` 校验 Schema 与落盘文件（未安装时跳过该项）。

## 快速使用

```python
from pathlib import Path
from core.board import Board
from core.dispatcher import Dispatcher
from adapters.cli_adapter import CLIAdapter

board = Board()  # 默认 ~/.agent-blackboard/boards/<project>/，可用显式 root 或 AGENT_BLACKBOARD_PROJECT
spec = {
    "schema_version": "1.1.0",
    "task_id": "task-demo-001",
    "title": "Demo change",
    "objective": "Add feature X and keep tests passing.",
    "workspace": {"repo_root": "/abs/path/to/repo", "base_commit": "<40-hex-base-sha>"},
    "frozen_boundaries": {"paths": ["migrations/**"]},
    "acceptance_commands": [{"id": "unit-tests", "command": "python3 -m pytest -q"}],
    "created_at": "2026-12-18T12:00:00Z",
}
board.create_task(spec)

adapter = CLIAdapter(
    developer_cmd=["python3", "my_developer_cli.py"],
    verifier_cmd=["python3", "my_verifier_cli.py"],
    notify_cmd=["python3", "my_notify_cli.py"],  # 或省略使用 ~/.agent-blackboard/outbox/notifications.jsonl
)
final_state = Dispatcher(board, adapter).run("task-demo-001")
print(final_state["state"], final_state["notification"])
```

- 开发者 CLI：在 `spec.workspace.repo_root` 运行，stdin 收到 JSON payload，stdout 输出 Artifact JSON。
- 复验 CLI：在临时沙箱目录运行，stdin 收到 JSON payload（含 `sandbox_dir`、`spec`、剥离 `summary` 的 `artifact`）；沙箱内只有 `git archive` 干净树（无 `.git`）、只读 `spec.json` 与 `diff.patch`；stdout 输出 Verify Verdict JSON。
- 通知 CLI：stdin 收到 `{event_id, task_id, state, brief}`；也可用 `CodyncOutreachAdapter(send_brief=...)` 获得本地至多一次账本与 `DeliveryUncertain` 语义。
- 父任务：在父 Spec 写 `child_task_ids`，先创建父任务，再创建带 `parent_task_id` 的子任务；`Dispatcher(board, adapter).run(parent_id)` 自动并行子任务、fan-in merge、Gate/Verify 与通知。


## 双仓对照基准（v0.1.0 发布门禁）

`benchmarks/` 提供可复现的 offline 协议测试与真实 Claude CLI 对照测试：

- `benchmarks/seed_repos.py`：确定性生成 `ledger` 与 `report` 两个小型多文件 Python 仓库（冻结 `tests/**`，初始测试失败）。
- `benchmarks/claude_worker.py`：`CLIAdapter` 的 developer/verifier worker，调用 `claude -p --output-format json --permission-mode bypassPermissions`，记录每次会话的 `usage` / `modelUsage` / `cost` 指标。
- `benchmarks/board_arm.py`：以两个并发顶层黑板任务跑两个仓库（Gate 由 core `GateRunner` 执行，复验由独立 Claude verifier 在 `git archive` 沙箱中执行）。
- `benchmarks/run_dual_repo.py`：seed 两套相同基线的仓库，顺序运行 baseline（单个 Claude 会话通过 `--add-dir` 同时处理两仓）与 blackboard arm，输出对照 JSON 并给出 `release_gate`。

受控条件：每次 Claude 会话 300s 超时、每个 arm 900s 超时、两台 arm 使用相同模型（记录并断言所有会话 `modelUsage` 只有同一个模型）、token 汇总口径为 `input + cache_creation + cache_read + output`。本次 2026-12-18 实测（`claude 2.1.352`，模型 `DeepSeek-Flash[1m]`，单次运行）：baseline 20.021s / 96,860 tokens / $0.1287；blackboard 36.947s / 342,664 tokens / $0.5498（2 developer + 2 verifier 会话）；两臂均通过验收，`release_gate.passed=true`。完整记录见 `benchmarks/dual-repo-2026-12-18.json`（单次观测，不代表统计分布）。

离线复测协议本身（不调用真实 Claude；在 `extensions/02-blackboard` 目录下执行）：

```bash
python3 -m py_compile benchmarks/*.py
python3 benchmarks/seed_repos.py --out /tmp/bench-seed
```

真实运行需要本机已登录的 `claude` CLI，写入结果用 `--result` 指定。

## 评审与历史

- 历史评审材料见 `docs/reviews/`（v2 方案与评审记录）。
- v3 变更摘要见 `CHANGELOG.md`；简短演进记录见 `HISTORY.md`。
- 许可：MIT（见 `LICENSE`）。
