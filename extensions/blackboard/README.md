# blackboard

`blackboard` 是 codync-diy 的 L7 协作执行层扩展（0.2.0）：基于共享黑板与确定性门禁的 Agent 开发协作状态机。它用结构化工件、确定性门禁、独立复验和人类升级流程，把开发任务变成可验证的交付过程。

## 适用范围（opt-in）

- 面向中大型、高可靠要求的开发任务，不是所有小任务的默认方案；小任务直接执行即可。
- 与 `outreach` 解耦，独立可用；需要通知人类时可选通过 `adapters/` 接入。

## 隔离说明

- 隔离是面向内部可信环境的协作式隔离，用于防止上下文与提示污染。
- 协调器是唯一写黑板进程，门禁在 `git archive` 干净树中执行，复验沙箱不含 `.git` 与黑板状态。
- 不提供容器或操作系统级强制隔离，不用于对抗恶意代码或敌意环境。

## 文档与结构

- `core/`：状态机、校验、门禁执行器与协调器；规格见 `core/board-state-machine-spec.md`
- `core/team_bindings.py`：只读团队绑定加载器（见下节）
- `schema/`：Spec / Artifact / Verdict 契约；`adapters/`：CLI 与通知适配器
- `benchmarks/`：双仓对照基准工具；`profiles/`：协作 profile
- 运行测试：`python3 -m unittest discover -s extensions/blackboard/tests`
- 版本记录见 [CHANGELOG.md](CHANGELOG.md)；仓库总览、分层关系与兼容信息见[根 README](../../README.md)

## 团队绑定配置（只读）

根入口 `codync-diy sync` 会把共享的 `team_profile.json` 投影为 `$CODYNC_HOME/blackboard/team_bindings.json`（Schema `codync-diy/blackboard-bindings/v1`）。`blackboard` 通过 `core/team_bindings.py` **只读**加载该文件，不写回、不依赖其他扩展：

```python
from core.team_bindings import (
    load_team_bindings, member_entry, members_for_blackboard_role, lens_bindings,
)

bindings = load_team_bindings(codync_home="/path/to/.codync")  # 文件不存在时返回 None
developers = members_for_blackboard_role(bindings, "developer")  # 黑板角色：coordinator/developer/verifier
lenses = lens_bindings(bindings)  # {member_key: ["verdict_only", ...]}
```

文件内容来自 `team_profile.json` 的成员 `governance_role` 与 `capabilities`：

- `admin` / `lead` → `blackboard_roles` 含 `coordinator`；
- 含 `worker:*` 能力 → `developer`；
- 含 `lens:*` 能力 → `verifier`，并在 `lenses` 中列出 lens 名称（`capability` 冒号后部分）。
- 旧形状兼容：旧 `workers` 条目未声明 `capabilities` 时默认注入 `worker:code`（→ `developer`）；旧 `lenses` 条目默认注入 `lens:verdict_only`（→ `verifier`）；旧 `admin`/`lead` 保留为 `coordinator`。`members` 条目不自动注入能力标签。

加载器只做只读校验与查询：文件缺失返回 `None`；文件不可读、JSON 非法、`schema` 不符或成员条目畸形抛出 `TeamBindingsError`，不会把损坏文件当作“无绑定”。绑定文件由 `codync-diy check` 与投影状态做 hash 一致性校验；`blackboard` 自身不维护第二份配置。
