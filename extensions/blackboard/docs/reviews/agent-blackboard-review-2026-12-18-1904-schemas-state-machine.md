# agent-blackboard — 立项评审稿：3 个 JSON Schema 与 `core/board.py` 状态机规格（v2）

- **时间**：2026-12-18 19:04（UTC+8）
- **绝对路径**：`D:\codex_home\projects\agent-blackboard\docs\reviews\agent-blackboard-review-2026-12-18-1904-schemas-state-machine.md`
- **状态**：**评审稿 v2** — 只交付数据契约与状态机规格，**尚未写实现代码**（按指令“过一遍评审再写代码”）。
- **项目目录**：`D:\codex_home\projects\agent-blackboard`
- **与 outreach 的关系**：零源码共享；不 import `codync-outreach`。人类通知只经 `adapters/` 极薄接口。
- **本稿来源**：初稿经一个独立评审代理逐条评审后，P0/P1 问题已吸收进 v2（见 §3）。

---

## 1. 本次交付物

| 文件 | 内容 |
|---|---|
| `schema/spec.schema.json` | `Spec`：目标、只读 Git 基线、冻结边界、可机验验收命令、复验提示、`max_failed_rounds` |
| `schema/artifact.schema.json` | `Handoff Artifact`：branch / base commit / commit SHA / changed files / 摘要句柄 / 附件句柄（含 sha256） |
| `schema/verdict.schema.json` | `Verdict`：机械门禁或独立复验的三值结论 `0=PASS / 1=BLOCK / 2=UNDECIDABLE` + 原因 + checks 日志句柄 + `attempt_id` + verify session handle |
| `core/board-state-machine-spec.md` | `core/board.py` 状态机、轮次、熔断、文件布局、原子写/哈希链历史、崩溃恢复、门禁/复验隔离、通知边界 |
| `README.md` | 项目定位与当前评审状态 |
| `LICENSE` | MIT（如评审另有决定可改） |

## 2. 设计摘要（评审先看这段）

- **共享黑板**：`<board_root>/tasks/<task_id>/` 下 `spec.json`、`state.json`、`history.jsonl`（唯一权威追加日志 + SHA-256 哈希链）、`artifacts/`、`verdicts/`、`logs/`；下游只拿 `task_id` / `artifact_id` / `verdict_id` / `attempt_id` / 文件路径 / commit SHA 句柄。
- **状态严格限定**：`SPEC_READY → IN_PROGRESS → GATE_CHECKING → VERIFYING → DONE | BLOCKED_FOR_HUMAN`。
- **轮次与熔断**：首次 `DISPATCH` 为 round 1；Gate `exit 1` 自动打回、round+1；同一任务连续失败轮数达到 `max_failed_rounds`（默认 2）→ `circuit_breaker` → `BLOCKED_FOR_HUMAN`；Gate `exit 0` 才进入 `VERIFYING`，由协调器在只含 Spec + diff + 干净 `git archive` 树的沙箱里拉起全新隔离上下文复验 Subagent；Verify `0` → `DONE`；Verify `1` 计入同一熔断；`2=UNDECIDABLE` 直接交人类。
- **只通知人类两个终态**：`DONE` / `BLOCKED_FOR_HUMAN` 各一条 ≤150 Unicode code point 简报（core 纯函数 `format_brief` 生成，adapter 只投递；`notification.event_id` 幂等，`mark_notified` 跨重启确认）；中间圈全部静默。
- **确定性/可恢复**：`board.py` 无 LLM/无网络；每任务文件锁；history 追加 + 哈希链，`state.json` 原子写且可从 history 重建；支持幂等重放、撕裂尾行恢复、in-flight 恢复策略；Spec 首次派发按规范化 JSON SHA-256 钉住。
- **门禁隔离**：命令必须在 `commit_sha` 的干净临时工作树执行（不在用户脏 checkout），固定 Git diff 参数、检查 `old_path+path` 冻结边界、聚合 Verdict 机器校验、日志/路径逃逸拒绝。

## 3. 独立评审发现与 v2 修正

独立评审（只读代理，读取 3 个 Schema + 状态机初稿）提出 P0 7 条、P1 8 条、P2 若干；v2 已处理：

| 评审项 | v2 处理 |
|---|---|
| P0-1 终态通知/收尾不一致 | §4.1 统一副作用契约：所有进入终态的路径（含熔断、UNDECIDABLE、ESCALATE）都设置 `finished_at`、清 `active_attempt_id`、写 `notification.pending`；所有进入 IN_PROGRESS 的路径都清 artifact/verdict 指针并设 `round_started_at` |
| P0-2 门禁跑脏 checkout / 复验无隔离 | §6.1 要求在 `commit_sha` 的临时干净树执行；§6.2 用 `git archive` 沙箱（无 `.git`/黑板/其他任务/开发者自述），只传规范化 Spec、diff、干净树 |
| P0-3 Gate Verdict 聚合未强制 | §3.4 明确 board 机器校验：gate checks 按 Spec 命令顺序/前缀、全部前序为 0、顶层等于第一条非 0、PASS 覆盖全部命令；synthetic check 仅保留 `baseline-integrity`/`frozen-boundaries`；log 路径限制在任务目录 |
| P0-4 冻结边界 rename 绕过/glob 未定义 | §6.1 明确 rename 同时检查 `old_path` 与 `path`；给出确定性 glob 方言（大小写敏感、`**` 跨段、`*`/`?`/`[...]` 段内匹配） |
| P0-5 崩溃恢复/幂等/撕裂尾缺失 | §7.2–7.3：history 哈希链 + `state.json` 一致性、仅允许撕裂尾行恢复、幂等重放（同 ID 同字节返回当前状态）、in-flight attempt 恢复策略 |
| P0-6 ID 归属/唯一性矛盾 | §3.1：`task_id` 由 board 生成且全局唯一；`artifact_id`/`verdict_id` 由生产者提供、仅在 task 内唯一；`attempt_id` 由 board 生成并绑定 verdict；Schema description 同步修正 |
| P0-7 并行子任务未建模 | 保留为待拍板问题 §9 #5，明确当前草案只按独立 task_id 组织（评审认为这不等于父子/fan-in 聚合）；请老板决定是否 MVP 就加 `parent_task_id`/子任务集合/聚合验收 |
| P1-1 门禁退出码/执行契约 | §6.1 规范 Linux `/bin/sh -c`、受控环境、超时杀进程组；0/1/2 原样，其他非零/超时→BLOCK，启动/基础设施异常→UNDECIDABLE；移除 126/127 特判；`duration_ms` 上限放宽到 24h |
| P1-2 记录无跨任务绑定 | §3.3/§7.2：规范化 JSON 定义、spec/artifact/verdict 文件 SHA-256 记入 state/history，加载/重复提交校验；history 哈希链 |
| P1-3 update_spec 生命周期 | §5：明确可改/不可改字段、同步 `max_failed_rounds`、history 先写含完整 Spec 快照再原子写 `spec.json`、加载校验恢复 |
| P1-4 路径约束 prose-only | Schema 增加相对路径 pattern；§3.2 明确 POSIX 规范化、拒绝 `..`/盘符/反斜杠、log resolve 必须落在任务目录（防 symlink 逃逸）、Windows 大小写冲突 |
| P1-5 diff 比较不确定 | §6.1 固定 Git flags `-c core.quotepath=false diff --name-status -z --find-renames`、排序比较、重复拒绝、branch 包含 commit 校验；允许空 diff（`changed_files` minItems=0）；`old_path` 仅 rename |
| P1-6 复验自证 | Verdict 新增必填 `attempt_id`；verify 必填 `producer_session_id` 且 `checks` 全局必填非空（至少 `independent-verify`）；协调器为唯一写板进程，隔离见 §6.2 |
| P1-7 通知内容/outreach 耦合与 150 字限制 | §8：core 纯函数生成中性简报，限定 **≤150 Unicode code points**，超长截断 147+`…`；`codync_outreach_adapter.py` 仅可选插件，core 不 import；outreach 调用细节不在 core |
| P1-8 state/history/notification 无 schema | 本轮仍按指令保持“3 个 JSON Schema”，在 §4/§7 用完整统一副作用契约与 state 快照字段/哈希链规则定义；后续实现时补单测与可选内部 schema |
| P2 若干 | `old_path` 仅 rename（schema else 拒绝）；artifacts 必填 `sha256`；保留 ID 校验；时间戳 board 严格校验；SHA-1/64 均支持（gitSha pattern）；日志按 attempt 隔离 |

**仍未在代码层面解决的**：并行子任务父子/fan-in 模型（需老板拍板）；state/history 未单独建 schema（为遵守“3 个 Schema”指令）；这些都在评审问题中明示。

## 4. 请评审/拍板的问题

见 `core/board-state-machine-spec.md` §9（8 项）：
1. `UNDECIDABLE (exit 2)` 去向：草案直接 `BLOCKED_FOR_HUMAN`（不耗重试）；或计入失败轮次最多重试 1 次？
2. 复验失败计入 2 轮熔断：草案 Gate/Verify 任一非 0 结束该轮，Verify 0 才 DONE；是否同意？
3. Spec 更新与冻结：`SPEC_READY` 可改部分字段，首次 `DISPATCH` 后钉死；是否同意？
4. 门禁命令形式：Linux `/bin/sh -c` 字符串 + 退出码归一化；还是要 argv 数组？
5. **并行子任务建模**：独立 task_id 还是引入 parent/child/fan-in/聚合验收？（独立评审重点指出）
6. 通知节点与简报：MVP 只在两个终态通知（原则提三节点）；core 生成 ≤150 code point 简报；是否同意？
7. `board_root` 默认位置（项目外状态目录 vs 仓库内 `.blackboard/` 且是否提交 Git）？
8. 复验隔离级别：`git archive` 沙箱是否够，还是需要容器/OS 级隔离？

## 5. 本地校验结果

- `jsonschema` 4.26.0 `Draft202012Validator.check_schema` + `FormatChecker`：3 个 Schema 全部通过。
- 合法样例通过：Spec、Artifact（含 renamed `old_path`、artifact sha256）、Gate PASS Verdict、Verify BLOCK Verdict。
- 非法样例全部拒绝：cwd `../x`、保留 check id `baseline-integrity`、绝对路径 `changed_files`、非 rename 带 `old_path`、artifact 缺 sha256、verify 缺 `producer_session_id`、verify 缺 `checks`、缺 `attempt_id`、result/exit_code 不匹配等。
- 文件编码：全部 UTF-8 无 BOM、LF。

## 6. 附录 A：`schema/spec.schema.json`（全文）

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "urn:agent-blackboard:schema:spec:1.0.0",
  "title": "Spec",
  "description": "Task specification stored on the shared blackboard. It is the single source of truth for the objective, frozen boundaries, read-only Git baseline, machine-verifiable acceptance commands, and retry limit. The board pins its sha256 at first dispatch; after that the file is read-only.",
  "type": "object",
  "additionalProperties": false,
  "required": [
    "schema_version",
    "task_id",
    "title",
    "objective",
    "workspace",
    "frozen_boundaries",
    "acceptance_commands",
    "created_at"
  ],
  "properties": {
    "schema_version": {
      "const": "1.0.0"
    },
    "task_id": {
      "$ref": "#/$defs/id",
      "description": "Stable task handle used by every artifact, verdict, history line, and notification. Assigned by the board."
    },
    "title": {
      "type": "string",
      "minLength": 1,
      "maxLength": 200
    },
    "objective": {
      "type": "string",
      "minLength": 1,
      "maxLength": 20000,
      "description": "What must be true when the task is done. Written once here; downstream agents read this file instead of copying prose between chats."
    },
    "workspace": {
      "type": "object",
      "additionalProperties": false,
      "required": [
        "repo_root",
        "base_commit"
      ],
      "properties": {
        "repo_root": {
          "type": "string",
          "minLength": 1,
          "maxLength": 1000,
          "description": "Absolute path to the Git repository checkout on the host filesystem."
        },
        "base_commit": {
          "$ref": "#/$defs/gitSha1",
          "description": "Read-only baseline commit. Every handoff is verified against this exact commit."
        }
      }
    },
    "frozen_boundaries": {
      "type": "object",
      "additionalProperties": false,
      "required": [
        "paths"
      ],
      "properties": {
        "paths": {
          "type": "array",
          "uniqueItems": true,
          "maxItems": 500,
          "items": {
            "type": "string",
            "minLength": 1,
            "maxLength": 500
          },
          "description": "Repository-relative paths or glob patterns that must not change in a handoff (for example 'migrations/**'). May be empty when nothing is frozen."
        },
        "notes": {
          "type": "string",
          "minLength": 1,
          "maxLength": 4000
        }
      }
    },
    "acceptance_commands": {
      "type": "array",
      "minItems": 1,
      "maxItems": 32,
      "description": "Ordered machine-verifiable acceptance gates. The gate runner executes them in order and stops at the first non-zero result. Exit code 0 = PASS, 1 = BLOCK, 2 = UNDECIDABLE; other process failures or timeouts are normalized by the runner as documented in the state-machine spec.",
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": [
          "id",
          "command"
        ],
        "properties": {
          "id": {
            "type": "string",
            "pattern": "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$",
            "description": "Check identifier, unique within the Spec; recorded in the gate Verdict. 'baseline-integrity' and 'frozen-boundaries' are reserved for synthetic gate checks.",
            "not": {
              "enum": [
                "baseline-integrity",
                "frozen-boundaries"
              ]
            }
          },
          "command": {
            "type": "string",
            "minLength": 1,
            "maxLength": 4000,
            "description": "Shell command executed from cwd. Its exit code is the gate signal."
          },
          "cwd": {
            "type": "string",
            "minLength": 1,
            "maxLength": 500,
            "default": ".",
            "description": "Working directory relative to workspace.repo_root; must not be absolute, contain '..' or backslashes.",
            "pattern": "^(?!/)(?![A-Za-z]:)(?!\\.\\.(?:/|$))(?!.*/\\.\\.(?:/|$)).+$"
          },
          "timeout_seconds": {
            "type": "integer",
            "minimum": 1,
            "maximum": 3600,
            "default": 600
          }
        }
      }
    },
    "verification": {
      "type": "object",
      "additionalProperties": false,
      "properties": {
        "instructions": {
          "type": "string",
          "minLength": 1,
          "maxLength": 4000,
          "description": "Optional extra black-box criteria for the independent verifier. It must not contain the developer's narrative or self-assessment."
        },
        "focus": {
          "type": "array",
          "uniqueItems": true,
          "maxItems": 32,
          "items": {
            "type": "string",
            "minLength": 1,
            "maxLength": 500
          }
        }
      }
    },
    "max_failed_rounds": {
      "type": "integer",
      "minimum": 1,
      "maximum": 10,
      "default": 2,
      "description": "Consecutive failed rounds that trip the circuit breaker and move the task to BLOCKED_FOR_HUMAN. MVP default is 2."
    },
    "created_at": {
      "$ref": "#/$defs/timestamp",
      "description": "When the Spec was created. The board writes UTC RFC 3339 timestamps."
    }
  },
  "$defs": {
    "id": {
      "type": "string",
      "pattern": "^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$"
    },
    "gitSha1": {
      "type": "string",
      "pattern": "^(?:[0-9a-f]{40}|[0-9a-f]{64})$",
      "description": "Git object id (SHA-1 40 hex or SHA-256 64 hex)."
    },
    "timestamp": {
      "type": "string",
      "format": "date-time",
      "pattern": "^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}(?:\\.\\d+)?Z$"
    }
  }
}
```

## 7. 附录 B：`schema/artifact.schema.json`（全文）

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "urn:agent-blackboard:schema:artifact:1.0.0",
  "title": "Handoff Artifact",
  "description": "A lightweight handle produced by an execution subagent (or the coordinator) for one round: branch, commit SHA, read-only base commit, changed file paths, and a short digest. Full context stays in files and Git; downstream consumers receive handles and read the baseline/diff themselves.",
  "type": "object",
  "additionalProperties": false,
  "required": [
    "schema_version",
    "artifact_id",
    "task_id",
    "round",
    "producer",
    "workspace",
    "changed_files",
    "summary",
    "created_at"
  ],
  "properties": {
    "schema_version": {
      "const": "1.0.0"
    },
    "artifact_id": {
      "$ref": "#/$defs/id",
      "description": "Handle for this handoff, unique within the task (at most one artifact per task_id and artifact_id). Supplied by the producer and validated by the board."
    },
    "task_id": {
      "$ref": "#/$defs/id",
      "description": "The Spec this handoff answers."
    },
    "round": {
      "type": "integer",
      "minimum": 1,
      "description": "Execution round that produced this handoff; must match the board's current round."
    },
    "producer": {
      "type": "string",
      "minLength": 1,
      "maxLength": 200,
      "description": "Identifier of the execution subagent or worker that produced the handoff (for example a spawned subagent id or a CLI adapter id)."
    },
    "workspace": {
      "type": "object",
      "additionalProperties": false,
      "required": [
        "repo_root",
        "base_commit",
        "branch",
        "commit_sha"
      ],
      "properties": {
        "repo_root": {
          "type": "string",
          "minLength": 1,
          "maxLength": 1000
        },
        "base_commit": {
          "$ref": "#/$defs/gitSha1",
          "description": "Read-only baseline from the Spec; the verifier receives only this baseline and the resulting diff."
        },
        "branch": {
          "type": "string",
          "minLength": 1,
          "maxLength": 255,
          "description": "Git branch containing the produced commit."
        },
        "commit_sha": {
          "$ref": "#/$defs/gitSha1",
          "description": "Commit containing the produced artifact. Must differ from base_commit and descend from it."
        }
      }
    },
    "changed_files": {
      "type": "array",
      "minItems": 0,
      "maxItems": 5000,
      "description": "File paths changed between base_commit and commit_sha (repository-relative POSIX path; duplicates rejected by the board; empty only for a valid empty-diff commit). The gate runner checks actual diff and frozen_boundaries before running acceptance commands.",
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": [
          "path",
          "change_type"
        ],
        "properties": {
          "path": {
            "type": "string",
            "minLength": 1,
            "maxLength": 1000,
            "pattern": "^(?!/)(?![A-Za-z]:)(?!\\.\\.(?:/|$))(?!.*/\\.\\.(?:/|$)).+$"
          },
          "change_type": {
            "enum": [
              "added",
              "modified",
              "deleted",
              "renamed"
            ]
          },
          "old_path": {
            "type": "string",
            "minLength": 1,
            "maxLength": 1000,
            "pattern": "^(?!/)(?![A-Za-z]:)(?!\\.\\.(?:/|$))(?!.*/\\.\\.(?:/|$)).+$"
          }
        },
        "allOf": [
          {
            "if": {
              "properties": {
                "change_type": {
                  "const": "renamed"
                }
              },
              "required": [
                "change_type"
              ]
            },
            "then": {
              "required": [
                "old_path"
              ]
            },
            "else": {
              "not": {
                "required": [
                  "old_path"
                ]
              }
            }
          }
        ]
      }
    },
    "summary": {
      "type": "string",
      "minLength": 1,
      "maxLength": 2000,
      "description": "Bounded digest for the board and human readers. The independent verifier must not treat this self-report as evidence."
    },
    "artifacts": {
      "type": "array",
      "maxItems": 128,
      "description": "Additional output file handles produced by the round. Paths are repository-relative POSIX paths (not inlined); each handle carries a sha256 digest.",
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": [
          "path",
          "sha256"
        ],
        "properties": {
          "path": {
            "type": "string",
            "minLength": 1,
            "maxLength": 1000,
            "pattern": "^(?!/)(?![A-Za-z]:)(?!\\.\\.(?:/|$))(?!.*/\\.\\.(?:/|$)).+$"
          },
          "sha256": {
            "type": "string",
            "pattern": "^[0-9a-f]{64}$"
          },
          "description": {
            "type": "string",
            "minLength": 1,
            "maxLength": 500
          }
        }
      }
    },
    "created_at": {
      "$ref": "#/$defs/timestamp"
    }
  },
  "$defs": {
    "id": {
      "type": "string",
      "pattern": "^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$"
    },
    "gitSha1": {
      "type": "string",
      "pattern": "^(?:[0-9a-f]{40}|[0-9a-f]{64})$",
      "description": "Git object id (SHA-1 40 hex or SHA-256 64 hex)."
    },
    "sha256": {
      "type": "string",
      "pattern": "^[0-9a-f]{64}$"
    },
    "timestamp": {
      "type": "string",
      "format": "date-time",
      "pattern": "^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}(?:\\.\\d+)?Z$"
    }
  }
}
```

## 8. 附录 C：`schema/verdict.schema.json`（全文）

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "urn:agent-blackboard:schema:verdict:1.0.0",
  "title": "Verdict",
  "description": "Structured result of a mechanical gate run or an independent black-box verification. The three-valued result is 0=PASS, 1=BLOCK, 2=UNDECIDABLE; every non-zero verdict carries a reason and log handles rather than pasted full text.",
  "type": "object",
  "additionalProperties": false,
  "required": [
    "schema_version",
    "verdict_id",
    "task_id",
    "artifact_id",
    "attempt_id",
    "round",
    "stage",
    "exit_code",
    "result",
    "reason",
    "produced_by",
    "created_at",
    "checks"
  ],
  "properties": {
    "schema_version": {
      "const": "1.0.0"
    },
    "verdict_id": {
      "$ref": "#/$defs/id",
      "description": "Stable handle for this verdict, unique within the board."
    },
    "task_id": {
      "$ref": "#/$defs/id"
    },
    "artifact_id": {
      "$ref": "#/$defs/id",
      "description": "Handoff artifact this verdict judges."
    },
    "attempt_id": {
      "type": "string",
      "pattern": "^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$",
      "description": "Board-issued attempt handle for the current phase/round (for example att-<task_id>-r001-gate). Binds the verdict to one active attempt; the board rejects stale or mismatched attempts."
    },
    "round": {
      "type": "integer",
      "minimum": 1
    },
    "stage": {
      "enum": [
        "gate",
        "verify"
      ],
      "description": "gate = mechanical acceptance commands; verify = independent isolated subagent black-box verification."
    },
    "exit_code": {
      "enum": [
        0,
        1,
        2
      ],
      "description": "0 = PASS, 1 = BLOCK (retryable failure), 2 = UNDECIDABLE (requires human decision)."
    },
    "result": {
      "enum": [
        "PASS",
        "BLOCK",
        "UNDECIDABLE"
      ]
    },
    "reason": {
      "type": "string",
      "minLength": 1,
      "maxLength": 4000,
      "description": "Why this verdict was produced. For BLOCK/UNDECIDABLE it names the failing check or ambiguity; never empty."
    },
    "produced_by": {
      "enum": [
        "gate_runner",
        "independent_subagent"
      ]
    },
    "producer_session_id": {
      "type": "string",
      "minLength": 1,
      "maxLength": 200,
      "description": "Fresh verifier session/launch handle. Required for stage=verify so the board can record which isolated subagent run produced the verdict; gate verdicts may omit it."
    },
    "checks": {
      "type": "array",
      "minItems": 1,
      "maxItems": 64,
      "description": "Required, non-empty. For gate: per-command results in execution order, including a single reserved synthetic check when baseline integrity or frozen boundaries fail. For verify: one or more independent black-box checks (at least 'independent-verify'). Full stdout/stderr stay in files referenced by log handles resolved relative to the task directory.",
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": [
          "id",
          "exit_code"
        ],
        "properties": {
          "id": {
            "type": "string",
            "minLength": 1,
            "maxLength": 128,
            "description": "Check identifier; for gate runs it must match the Spec acceptance_commands[].id sequence (or a reserved synthetic id); for verify runs use 'independent-verify' or another free-form id."
          },
          "exit_code": {
            "enum": [
              0,
              1,
              2
            ]
          },
          "raw_exit_code": {
            "type": "integer",
            "minimum": 0,
            "maximum": 255,
            "description": "Process exit status before 0/1/2 normalization, when a process actually exited."
          },
          "duration_ms": {
            "type": "integer",
            "minimum": 0,
            "maximum": 86400000
          },
          "reason": {
            "type": "string",
            "minLength": 1,
            "maxLength": 1000
          },
          "log": {
            "type": "object",
            "additionalProperties": false,
            "required": [
              "path"
            ],
            "properties": {
              "path": {
                "type": "string",
                "minLength": 1,
                "maxLength": 1000
              },
              "sha256": {
                "$ref": "#/$defs/sha256"
              }
            }
          }
        }
      }
    },
    "created_at": {
      "$ref": "#/$defs/timestamp"
    }
  },
  "allOf": [
    {
      "if": {
        "properties": {
          "exit_code": {
            "const": 0
          }
        },
        "required": [
          "exit_code"
        ]
      },
      "then": {
        "properties": {
          "result": {
            "const": "PASS"
          }
        }
      }
    },
    {
      "if": {
        "properties": {
          "exit_code": {
            "const": 1
          }
        },
        "required": [
          "exit_code"
        ]
      },
      "then": {
        "properties": {
          "result": {
            "const": "BLOCK"
          }
        }
      }
    },
    {
      "if": {
        "properties": {
          "exit_code": {
            "const": 2
          }
        },
        "required": [
          "exit_code"
        ]
      },
      "then": {
        "properties": {
          "result": {
            "const": "UNDECIDABLE"
          }
        }
      }
    },
    {
      "if": {
        "properties": {
          "stage": {
            "const": "gate"
          }
        },
        "required": [
          "stage"
        ]
      },
      "then": {
        "properties": {
          "produced_by": {
            "const": "gate_runner"
          }
        }
      }
    },
    {
      "if": {
        "properties": {
          "stage": {
            "const": "verify"
          }
        },
        "required": [
          "stage"
        ]
      },
      "then": {
        "properties": {
          "produced_by": {
            "const": "independent_subagent"
          }
        },
        "required": [
          "producer_session_id"
        ]
      }
    }
  ],
  "$defs": {
    "id": {
      "type": "string",
      "pattern": "^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$"
    },
    "sha256": {
      "type": "string",
      "pattern": "^[0-9a-f]{64}$"
    },
    "timestamp": {
      "type": "string",
      "format": "date-time",
      "pattern": "^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}(?:\\.\\d+)?Z$"
    }
  }
}
```

## 9. 附录 D：`core/board-state-machine-spec.md`（全文）

````markdown
# `core/board.py` 状态机规格（评审稿 v2）

- **状态**：待评审（本文件只定义规格，未写实现代码）
- **日期**：2026-12-18（v2 吸收独立评审意见后的修订）
- **范围**：`agent-blackboard` MVP 的共享黑板、状态迁移、轮次与熔断、门禁/复验结果的确定性落盘。不包含 LLM 调用、网络调用、聊天平台 SDK；不依赖 `codync-outreach` 源码。
- **配套契约**：`schema/spec.schema.json`、`schema/artifact.schema.json`、`schema/verdict.schema.json`

---

## 1. 设计铁律

1. **单一事实源**：任务的全部定义、产物句柄、门禁/复验结论、状态与历史都落盘在黑板目录（Filesystem）；代码本身在 Git。下游读文件和 Git diff，不靠聊天转述。
2. **句柄传递**：跨阶段只传轻量句柄（`task_id` / `artifact_id` / `verdict_id` / `attempt_id` / 文件路径 / `base_commit` / `commit_sha`）。长文本、日志、diff 不入 JSON 正文，只留路径（附 `sha256`）。
3. **确定性状态机**：`core/board.py` 只做本地文件读写 + 校验 + 状态迁移，无 LLM、无网络。相同输入序列必然得到相同状态；时间戳与 ID 生成通过可注入 clock/id 源保证测试确定性。
4. **事件驱动**：门禁/复验结果一产生就写入黑板并立即迁移状态；不轮询聊天记录，不靠模型回复“收到/已派发”。
5. **失败闭环**：门禁 `1=BLOCK` 自动打回重试；同一任务连续失败轮数达到阈值（MVP 默认 2）由机械熔断转 `BLOCKED_FOR_HUMAN`；`2=UNDECIDABLE` 直接交给人类决策。人类只在 `DONE` / `BLOCKED_FOR_HUMAN` 收到一条 ≤150 字简报。
6. **隔离与不可变**：门禁命令在干净的 `commit_sha` 工作树里跑；独立复验在只含 Spec + diff + 干净树的沙箱里跑，看不到黑板目录/开发者上下文。Spec 在首次派发时被哈希钉住；Artifact、Verdict、History、Log 一律只追加，不覆盖、不修改。
7. **零共享源码**：本规格与实现不引用 `codync-outreach`；人类通知通过 `adapters/base.py` 的薄接口注入（core 不 import adapters）。

---

## 2. 黑板目录布局

`board_root` 是构造 `Board` 时显式传入的目录（项目外状态目录或仓库内 `.blackboard/` 均可配置）。布局如下：

```
<board_root>/
├── tasks/
│   └── <task_id>/
│       ├── spec.json                      # Spec 契约（规范化 JSON；SPEC_READY 后只读）
│       ├── state.json                     # 当前状态的物化快照（可从 history 重建）
│       ├── history.jsonl                  # 唯一权威追加日志（哈希链；一行一个事件）
│       ├── artifacts/
│       │   └── round-<NNN>/<artifact_id>.json
│       ├── verdicts/
│       │   └── round-<NNN>/<verdict_id>.json
│       └── logs/
│           └── round-<NNN>/<attempt_id>/<check_id>.log
└── locks/
    └── <task_id>.lock                     # 每任务独立文件锁（不跨任务持锁）
```

- 目录/文件全部 UTF-8 无 BOM、LF 换行（JSON 与 JSONL 文本）。
- `<NNN>` 是三位补零的轮次号（`001`、`002`…）。
- 同一 `task_id` 的目录创建是原子操作（`os.mkdir`），创建成功即代表任务存在；不提供硬删除 API。MVP 不做垃圾回收。
- 每个任务独立锁文件；两个并行任务互不阻塞。
- `logs/` 按 `attempt_id` 隔离；同一 attempt 崩溃重跑时日志追加而不是覆盖，Verdict 记录日志句柄与当时 `sha256`。

---

## 3. 数据契约与校验

`board.py` 在写入任何对象前，必须按对应 schema 的同等约束校验（拒绝未知字段、错误类型、越界值、非 UTC 时间戳、不可能日历日期）：

| 对象 | Schema | 何时校验 | 关键不可变/一致性约束 |
|---|---|---|---|
| Spec | `schema/spec.schema.json` | `create_task` / `update_spec` | `task_id`、`workspace`、`created_at` 在创建后不可改；首次 `DISPATCH` 时计算并记录 `spec_sha256`；之后哈希不匹配 `IntegrityError` |
| Handoff / Artifact | `schema/artifact.schema.json` | `submit_artifact` | `task_id` 匹配；`round` 等于当前轮次；`workspace.base_commit` 等于 Spec 的 `base_commit`；`commit_sha != base_commit`；`artifact_id` 在 task 内唯一；`changed_files` 路径唯一且规范化 |
| Verdict | `schema/verdict.schema.json` | `record_verdict` | `task_id`、`artifact_id`、`round`、`attempt_id` 与当前待判决对象一致；`stage` 与当前状态匹配；`exit_code` 与 `result` 一致；`verdict_id` 在 task 内唯一；verify 必须带 `producer_session_id` |

### 3.1 ID 归属与唯一性

- `task_id`：**全局唯一**，由 `Board.create_task` 生成（默认 `task-<YYYYMMDD>-<8hex>`，hex 来自可注入 ID 源）；也接受调用方传入，但若 `tasks/<task_id>` 已存在则 `ValidationError`。
- `artifact_id` / `verdict_id`：由产物/结论生产者提供，**在同一 `task_id` 内唯一**（不同任务可重复；引用必须带 `task_id` 语境）。重复同 ID 只有在“字节完全一致的幂等重放”时允许，否则 `IntegrityError`。
- `attempt_id`：由 board 在每次进入执行/门禁/复验阶段时确定性生成并写入 state（`att-<task_id>-r<NNN>-develop|gate|verify`）；Verdict 必须带匹配的 `attempt_id`，防止上一轮/上一阶段的迟到结论写进当前状态。

### 3.2 路径规则（规范化 + 机器强制）

- 所有仓库相对路径（`Spec.acceptance_commands[].cwd`、`Artifact.changed_files[].path/old_path`、`Artifact.artifacts[].path`）使用 **POSIX 相对路径**：禁止绝对路径、盘符、反斜杠、`..` 段、空段/重复斜杠；`.` 作为 `cwd` 允许，其余按 `posixpath.normpath` 规范化后必须保持不变。Schema pattern 已拒绝前导 `/`、盘符与 `..`；board 再拒绝反斜杠并做完整规范化校验。
- `Artifact.changed_files[].old_path` 仅允许出现在 `change_type="renamed"`；非 renamed 带 `old_path` 直接拒绝。
- `Verdict.checks[].log.path` 必须相对于 `tasks/<task_id>/`，解析后必须落在任务目录内（拒绝穿过 symlink 逃逸）；`startswith` 不能代替 `resolve().is_relative_to(task_dir)`。
- Windows 下同时做大小写归一化冲突检查（同一路径仅大小写不同视为重复）。
- 路径的 Git 规范化：以 Git 路径（POSIX）为准；`changed_files` 的 `path` 与 `old_path` 都参与冻结边界检查。

### 3.3 规范化 JSON 与哈希

`spec.json` 的规范化字节定义为：`json.dumps(spec, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"`，UTF-8 无 BOM。`spec_sha256` 是这串字节的 SHA-256。Artifact/Verdict 文件也按同样规范化 JSON 写出，并记录各自的 SHA-256 到 state/history；加载或重复提交时校验文件字节哈希，发现被篡改 → `IntegrityError`。

### 3.4 Verdict 聚合一致性（board 必须强制）

- `stage="gate"`：
  - `checks` 非空；若首条为 synthetic check，只能是唯一的 `id ∈ {"baseline-integrity", "frozen-boundaries"}`（`Spec.acceptance_commands[].id` 禁止使用这两个保留名）；
  - 否则 `checks[].id` 必须严格等于 `Spec.acceptance_commands[].id` 的前缀（按 Spec 顺序，不能跳、不能重复），前面所有已执行检查 `exit_code == 0`；
  - 顶层 `exit_code` == 第一条非 0 check 的 `exit_code`；全部 0 则 `exit_code == 0`；`exit_code == 0` 要求 `checks` 覆盖全部验收命令且全 0；
  - 任一 `log.path` 必须落在任务目录内。
- `stage="verify"`：`checks` 非空；每条 check 的 `id` 唯一；若 `checks` 存在非 0，顶层 `exit_code` 必须等于第一条非 0；全 0 则顶层必须 0；Verify PASS 不允许夹带非 0 check。
- 不满足 → `ValidationError`，不写盘、不迁移。

### 3.5 默认值与时间

- Schema 中 `default` 只作文档；`board.py` 显式填充：`cwd="."`、`timeout_seconds=600`、`max_failed_rounds=2`。
- 时间戳由可注入 clock 产生 UTC RFC 3339（`YYYY-MM-DDTHH:MM:SSZ`，无小数秒）；格式不匹配或日期非法 → `ValidationError`。`now` 参数仅用于测试，必须经同规则校验。

---

## 4. 状态与迁移表

状态严格限定为以下 6 个，MVP 不新增状态：

```
SPEC_READY → IN_PROGRESS → GATE_CHECKING → VERIFYING → DONE
                    ↑              │            │
                    └──────────────┴────────────┴──→ BLOCKED_FOR_HUMAN
```

### 4.1 统一副作用契约（所有迁移都必须满足）

- **进入 `IN_PROGRESS`**（首次 `DISPATCH` 或失败后重试）：清空 `active_artifact_id`、`active_artifact_sha256`、`last_verdict_id`、`last_verdict_sha256`；设置 `round_started_at=now`；设置 `active_attempt_id=att-<task_id>-r<NNN>-develop`。
- **进入 `GATE_CHECKING`**：写 Artifact 文件并记录 `active_artifact_id` / `active_artifact_sha256`；设置 `active_attempt_id=att-<task_id>-r<NNN>-gate`。
- **任何写入 Verdict 的迁移**：先写 Verdict 文件（不可变），再设置 `last_verdict_id` / `last_verdict_sha256`。
- **进入 `VERIFYING`**：设置 `active_attempt_id=att-<task_id>-r<NNN>-verify`；保留 `last_verdict_id`（gate verdict）。
- **进入终态 `DONE` 或 `BLOCKED_FOR_HUMAN`**（无论来自 `VERIFY_PASS`、`VERIFY_FAIL` 熔断、`GATE_FAIL` 熔断、`GATE_UNDECIDABLE`、`VERIFY_UNDECIDABLE` 还是 `ESCALATE`）：`finished_at=now`；`active_attempt_id=null`；`notification={"pending":true,"event_id":"<task_id>:<seq_new>","state":<新状态>,"created_at":now}`；`DONE` 时 `blocked_reason=null`，`BLOCKED_FOR_HUMAN` 时 `blocked_reason` 必须非空（取 Verdict reason 或 ESCALATE reason）。
- **每个迁移**：`seq += 1`；`updated_at=now`；写入一条 history 记录（含迁移后完整 state 快照与哈希链字段）。

### 4.2 迁移表

| 当前状态 | 事件 | 守卫 | 下一状态 | 副作用（除 §4.1 统一契约外） |
|---|---|---|---|---|
| （无） | `CREATE` | Spec 校验通过；`task_id` 不存在 | `SPEC_READY` | 写 `spec.json`；`seq=1`；`round=0`；`consecutive_failures=0`；`max_failed_rounds=spec.max_failed_rounds ?? 2`；`spec_sha256=null`；`notification=null` |
| `SPEC_READY` | `DISPATCH` | Spec 可读；`spec_sha256` 为空或等于当前 Spec 哈希 | `IN_PROGRESS` | `round=1`；`spec_sha256=当前 Spec 哈希` |
| `IN_PROGRESS` | `SUBMIT_ARTIFACT` | Artifact 校验通过；`round == state.round`；无重复 artifact_id | `GATE_CHECKING` | 写 Artifact；进入 `GATE_CHECKING` |
| `GATE_CHECKING` | `GATE_PASS` | Gate Verdict 校验通过；`attempt_id` 匹配；`artifact_id`/`round` 匹配；`exit_code=0` | `VERIFYING` | 写 Verdict；`last_verdict_id/hash`；**不重置** `consecutive_failures`；进入 `VERIFYING` |
| `GATE_CHECKING` | `GATE_FAIL` | Gate Verdict 校验通过；匹配；`exit_code=1` | `IN_PROGRESS` 或 `BLOCKED_FOR_HUMAN` | 写 Verdict；`last_verdict_id/hash`；`consecutive_failures += 1`；若 `>= max_failed_rounds` → `BLOCKED_FOR_HUMAN`（`blocked_reason` 含轮次/失败摘要/verdict_id）；否则 `IN_PROGRESS` 且 `round += 1` |
| `GATE_CHECKING` | `GATE_UNDECIDABLE` | Gate Verdict 校验通过；匹配；`exit_code=2` | `BLOCKED_FOR_HUMAN` | 写 Verdict；`last_verdict_id/hash`；`blocked_reason=verdict.reason`；`consecutive_failures` 不再增加 |
| `VERIFYING` | `VERIFY_PASS` | Verify Verdict 校验通过；`attempt_id` 匹配；`exit_code=0` | `DONE` | 写 Verdict；`last_verdict_id/hash`；`consecutive_failures=0`；进入终态 |
| `VERIFYING` | `VERIFY_FAIL` | Verify Verdict 校验通过；匹配；`exit_code=1` | `IN_PROGRESS` 或 `BLOCKED_FOR_HUMAN` | 写 Verdict；`last_verdict_id/hash`；`consecutive_failures += 1`；达到阈值 → `BLOCKED_FOR_HUMAN`（`blocked_reason`）；否则 `IN_PROGRESS` 且 `round += 1` |
| `VERIFYING` | `VERIFY_UNDECIDABLE` | Verify Verdict 校验通过；匹配；`exit_code=2` | `BLOCKED_FOR_HUMAN` | 写 Verdict；`last_verdict_id/hash`；`blocked_reason=verdict.reason` |
| 任意非终态 | `ESCALATE` | 必须带非空 `reason` | `BLOCKED_FOR_HUMAN` | `blocked_reason=reason`；进入终态（保留已有 artifact/verdict 指针作审计） |

明确禁止：

- 任何未列出的 `(状态, 事件)` 组合一律抛 `InvalidTransition`，不写任何文件。
- **不改变状态的管理事件**（仍写 history、`seq += 1` 并维护哈希链，但不属于上表迁移）：`SPEC_UPDATED`（仅 `SPEC_READY`，字段限制见 §5）；`NOTIFY_ACK`（仅终态且 `event_id` 等于 `notification.event_id`，由 `mark_notified` 触发）。除此之外没有其他管理事件。
- `DONE` / `BLOCKED_FOR_HUMAN` 是终态；MVP 没有自动迁出，也没有“人类点击后恢复”的状态。人工处理完成视为新任务。
- 不允许从 `SPEC_READY` 直接跳 `GATE_CHECKING`/`VERIFYING`/`DONE`；`IN_PROGRESS` 不能直接 `DONE`；`GATE_CHECKING` 不能直接 `DONE`。
- `GATE_FAIL`/`VERIFY_FAIL` 只在“当前轮次结束为失败”时计数一次；同一轮不可能同时产生 Gate 和 Verify 两个失败（Gate 失败即结束本轮，Gate 通过后才进入 Verify）。

### 4.3 轮次（round）与熔断

- `round` 是执行尝试序号：首次 `DISPATCH` 为 1；每次从 `GATE_CHECKING`/`VERIFYING` 打回重试进入 `IN_PROGRESS` 时 `round += 1`。
- 执行 subagent 的 Artifact 必须写当前 `state.round`；写错轮次直接拒绝。
- `circuit_breaker.decide(failures_after_increment, max_failed_rounds) -> "RETRY" | "BLOCK"`：`failures_after_increment < max_failed_rounds` → `RETRY`；`>= max_failed_rounds` → `BLOCK`。
- `max_failed_rounds` 默认 2，可由 Spec 的 `max_failed_rounds` 覆盖（1..10）。
- 只有 `VERIFY_PASS` 到 `DONE` 才把 `consecutive_failures` 归零；`GATE_FAIL` 与 `VERIFY_FAIL` 都计入同一连续失败计数；`*_UNDECIDABLE` 直接 `BLOCKED_FOR_HUMAN`，不计入重试次数。
- 示例：
  - 第 1 轮 Gate 1 → `failures=1` → 重试；第 2 轮 Gate 1 → `failures=2` → `BLOCKED_FOR_HUMAN`。
  - 第 1 轮 Gate 0、Verify 1 → `failures=1` → 重试；第 2 轮 Gate 0、Verify 0 → `DONE`。
  - 第 1 轮 Gate 2 → `UNDECIDABLE` → 直接 `BLOCKED_FOR_HUMAN`。

---

## 5. Spec 的“活”与冻结

- Spec 的 JSON 文件是任务的唯一规范来源。允许在 `SPEC_READY` 阶段通过 `update_spec(task_id, spec)` 更新：`title`、`objective`、`frozen_boundaries`、`acceptance_commands`、`verification`、`max_failed_rounds`。
- **不可变字段**（`update_spec` 修改即 `ValidationError`）：`schema_version`、`task_id`、`workspace`、`created_at`。
- `update_spec` 必须在同一任务锁内：校验完整 Spec → 规范化序列化 → 在 `history.jsonl` 追写 `SPEC_UPDATED` 事件（`payload` 含完整新 Spec 与 `spec_sha256`，`state` 快照里的 `max_failed_rounds` 同步更新）→ 原子写 `spec.json`。加载时若 `spec.json` 缺失或哈希不等于最后一条 `SPEC_UPDATED`/`CREATE` 记录的 `spec_sha256`，从 history 的最后 Spec 快照恢复或报 `IntegrityError`（fail closed，不猜测）。
- 首次 `DISPATCH` 时记录 `spec_sha256`；此后任何 `update_spec` 被拒绝，`submit_artifact`/`record_verdict` 都先验证当前 `spec.json` 哈希等于 `state.spec_sha256`；不相等 → `IntegrityError`（不自动改状态）。
- 修改已派发任务的 Spec：新建任务，或人类显式处理旧任务；MVP 不提供自动改 Spec 的迁移。

---

## 6. 门禁与独立复验

### 6.1 `gate_runner`（机械门禁，确定性本地执行）

输入：`Spec`、当前轮 `Artifact`、`attempt_id`、仓库路径。

**干净工作树**：`gate_runner` 必须从 `commit_sha` 在临时目录物化一份干净树（推荐 `git worktree add --detach <tmp> <commit_sha>` 或 `git archive` 解包）并在临时目录执行门禁；不得在用户的脏 checkout（含未提交/未跟踪文件）里跑命令。运行结束清理临时目录。工作树物化失败 → `exit_code=2`（UNDECIDABLE）。

按以下顺序执行，任一步非 0 立即停止：

1. **基线完整性检查**（Git 固定参数，不依赖用户 diff 配置）：
   - `repo_root` 存在且是 Git 仓库；`base_commit`、`commit_sha` 可解析；`commit_sha != base_commit`；
   - `base_commit` 是 `commit_sha` 的祖先（`git merge-base --is-ancestor base_commit commit_sha`）；
   - Artifact `branch` 的 ref 可解析且包含 `commit_sha`（`git merge-base --is-ancestor commit_sha <branch_ref>`）；
   - 实际 diff 固定用 `git -c core.quotepath=false diff --name-status -z --find-renames base_commit commit_sha` 解析，得到的规范化路径集合/重命名 `old_path` 必须与 Artifact `changed_files` 完全一致（顺序按规范化路径排序比较；重复路径拒绝）；否则属于“产物句柄错误” → synthetic check `id="baseline-integrity"`、`exit_code=1`（BLOCK）；
   - Git 仓库/对象不可读、工作树物化失败、执行环境异常属于基础设施错误 → synthetic check `id="baseline-integrity"`、`exit_code=2`（UNDECIDABLE）。
2. **冻结边界检查**：对实际 diff 的每个路径（重命名同时检查 `old_path` 与 `path`；新增/删除检查对应路径）与 `Spec.frozen_boundaries.paths` 匹配；命中即 synthetic check `id="frozen-boundaries"`、`exit_code=1`（BLOCK），`reason` 列出命中路径；不执行验收命令。
   - **Glob 语义**：模式与路径均为规范化 POSIX 相对路径，大小写敏感；按 `/` 分段匹配，`**` 匹配零或多段，段内 `*` 匹配任意非 `/` 字符，`?` 匹配单个非 `/` 字符，`[...]` 字符类；模式不得含绝对路径/`..`/反斜杠；要冻结整个目录写作 `dir/**`。非法模式 → `ValidationError`。
3. **验收命令**：按 `Spec.acceptance_commands` 顺序，在干净工作树内以 **Linux `/bin/sh -c <command>`**（MVP 规范环境）执行，工作目录 `worktree/<cwd>`（解析后必须在工作树内）；超时按 `timeout_seconds` 计，超时杀死整个进程组；环境为受控环境（继承 `PATH`、`LANG=C.UTF-8`、隔离的 `HOME`，附带 `AGENT_BLACKBOARD_TASK_ID` / `ROUND` / `ATTEMPT_ID`；不依赖当前目录的未跟踪文件）。
   - stdout/stderr 追加写入 `logs/round-NNN/<attempt_id>/<check_id>.log`（按 attempt 隔离；Verdict 记录该日志相对任务目录的 `path` 与当前 `sha256`）；
   - 每个已执行命令写入 `checks[]`（按执行顺序）：进程退出 `0`→`0` PASS；`1`→`1` BLOCK；`2`→`2` UNDECIDABLE；其他非零退出或超时→`1` BLOCK（保留 `raw_exit_code` 或 `reason` 说明超时）；进程无法启动/物化工作树等基础设施异常→`2` UNDECIDABLE。
   - 第一个非 0 结果即顶层 `exit_code`/`result`；全部通过则 `exit_code=0`、`reason="all N acceptance commands passed"`。门禁自身无 LLM、无网络决策。
4. 产出 Verdict：`stage="gate"`、`produced_by="gate_runner"`、`task_id`、`artifact_id`、`attempt_id`、`round` 与当前一致；通过 `board.record_verdict` 写盘并触发状态迁移。

### 6.2 独立复验（`VERIFYING`）

- 只有 Gate `exit_code=0` 后进入 `VERIFYING`。
- `dispatcher` 通过 `adapter.spawn_subagent` 拉起一个**全新隔离上下文**的复验 subagent：
  - 复验沙箱目录由协调器构造，**只包含**：`git archive` 解包出的 `commit_sha` 干净树（不含 `.git`，看不到其他分支/reflog/黑板目录）、只读的规范化 `spec.json`（已钉住哈希的那份）、以及 `diff.patch`（`git diff base_commit commit_sha`）。复验 subagent 的工作目录在沙箱内；
  - 显式禁止传入/不可访问：开发者对话与自述、`artifact.summary`、Gate 日志、`history.jsonl`、其他任务目录、`<board_root>`；
  - 复验 subagent 以全新 session 启动（`producer_session_id` 必填，由 adapter 记录 launch/session handle），执行黑盒检查并返回 `stage="verify"` 的 Verdict（`produced_by="independent_subagent"`，`checks` 至少 1 条，如 `id="independent-verify"`）；结束后立即销毁上下文，不驻留、不维护人格状态；失败/超时返回 `exit_code=2` 或由协调器 `escalate`。
- Verdict 仍走 `board.record_verdict` 的同一校验与状态迁移：0→`DONE`；1→重试或熔断；2→`BLOCKED_FOR_HUMAN`。协调器是写黑板的唯一可信进程；adapter 返回的结构化 Verdict 由协调器验证并记录。

---

## 7. `board.py` 公开接口、事务与恢复

### 7.1 接口

```python
class Board:
    def __init__(self, root: str | Path, clock=None, id_source=None): ...

    def create_task(self, spec: dict, *, now: str | None = None) -> dict: ...
    def get_task(self, task_id: str) -> dict: ...
    def list_tasks(self, state: str | None = None) -> list[dict]: ...
    def update_spec(self, task_id: str, spec: dict, *, now: str | None = None) -> dict: ...
    def dispatch(self, task_id: str, *, now: str | None = None) -> dict: ...
    def submit_artifact(self, task_id: str, artifact: dict, *, now: str | None = None) -> dict: ...
    def record_verdict(self, task_id: str, verdict: dict, *, now: str | None = None) -> dict: ...
    def escalate(self, task_id: str, reason: str, *, now: str | None = None) -> dict: ...
    def mark_notified(self, task_id: str, event_id: str, *, now: str | None = None) -> dict: ...
    def get_history(self, task_id: str) -> list[dict]: ...
    def get_artifact(self, task_id: str, artifact_id: str) -> dict: ...
    def get_verdict(self, task_id: str, verdict_id: str) -> dict: ...
```

- `create_task` 接收待建 Spec；若调用方未给 `task_id`，板子生成 `task-<YYYYMMDD>-<8hex>` 后再按 `spec.schema.json` 校验；支持测试注入 clock/id_source。
- 方法返回迁移后的完整 `state` dict（不含秘密）。

### 7.2 事务、历史权威与哈希链

- 所有会写盘的方法在任务锁内执行；锁等待默认 30 秒，超时 `LockTimeout`；进程崩溃时 OS 自动释放锁。
- **`history.jsonl` 是唯一权威**，`state.json` 是物化视图：
  - 每条 history 行包含：`seq`、`event`、`from_state`、`to_state`、`round`、`consecutive_failures`、`at`、`payload`（短字段/ID/原因；`SPEC_UPDATED` 含完整 Spec）、`state`（迁移后完整快照）、`prev_hash`（上一条 `entry_hash`，首条为 64 个 `0`）、`entry_hash`（对该行除 `entry_hash` 外规范化 JSON 的 SHA-256）；
  - 写事务顺序：在锁内计算新 state → 按规范化 JSON 追加一行 history 并 `fsync` → 原子写 `state.json`（临时文件 + `fsync` + `os.replace`）→ 释放锁；
  - 加载时：校验哈希链；`state.json` 仅在 `seq` 与 `history_head_hash` 都等于 history 最后一行时采用，否则从最后 history 快照重建 `state.json`；若 history 中间行无法解析/哈希链断裂/`state.json` 领先于 history，抛 `IntegrityError`（fail closed）。
  - **撕裂尾行恢复**：仅允许最后一行因崩溃不完整（无换行或 JSON 解析失败）时，在任务锁内丢弃该尾行并重建 `state.json`；中间行损坏仍为 `IntegrityError`。
- **写盘前校验 once more**：`spec.json` 哈希、当前 artifact/verdict 文件哈希与 state 记录一致；不一致 `IntegrityError`。

### 7.3 幂等重放与崩溃恢复

- **重放**：丢失响应后的重试必须安全——`dispatch` 对已经 `IN_PROGRESS` 且同一 `round` 的重复调用返回当前 state（不新增 history）；`submit_artifact` / `record_verdict` 若同 ID 文件已存在且规范化字节完全一致，返回当前 state（幂等，不重复写）；同 ID 不同字节 → `IntegrityError`。
- **崩溃恢复（由 dispatcher 执行，board 不自动改状态）**：
  - `GATE_CHECKING`：state 保留 `active_artifact_id` 与 `active_attempt_id`；重启后 dispatcher 可对同一 artifact/attempt 重跑门禁（同一 `attempt_id`，日志按 attempt 追加），或 `escalate`；
  - `VERIFYING`：保留 `active_artifact_id` 与 `active_attempt_id`；重启后 dispatcher 可重新拉起全新隔离复验（新 `producer_session_id`；`attempt_id` 仍绑定当前状态），或 `escalate`；
  - `IN_PROGRESS`：保留 `round` 与 `active_attempt_id`；重启后可让执行 subagent 继续/重做同一轮（Artifact 每轮只接受第一个合法提交），无法恢复则 `escalate`；
  - 所有恢复动作最终都落到同一 6 状态机与同一校验。
- 进程崩溃/重复投递不能绕过 `round`、`attempt_id`、`artifact_id`/`verdict_id` 唯一性与 Spec 哈希校验。

### 7.4 并发、并行与隔离

- 锁粒度是 `task_id`：一个任务同一时刻只有一个写事务；不同任务可并行。
- 并行子任务在本草案中由 dispatcher 以多个 `task_id` 组织（每个子任务有自己的 Spec/目录/锁/分支/worktree），board 状态机仍是每任务 6 状态；父任务 fan-in/合并验收由 dispatcher/profile 编排，尚未进入 schema 状态机（见 §9 待拍板 #6）。离线并行测试会创建两个无写冲突的子任务并断言重叠执行且互不阻塞。
- 两个 subagent 各自使用独立隔离工作目录/上下文；完成即销毁；产物通过 Artifact 句柄登记回黑板。

---

## 8. 人类通知边界（MVP）

- `board.py` 不发通知、不 import 任何适配器；终态只在 state 写 `notification`（见 §4.1）及幂等键 `event_id`。
- **简报由 core 的纯函数 `format_brief(state, task_id, reason)` 生成**（不依赖聊天平台）：先做空白归一化，再生成中性文本（包含状态、任务 ID、阻断原因/关键决策点）；长度上限 **≤150 个 Unicode code point**（按 Python `len()` 计，中文/英文/emoji 各算 1），超长时截断到 147 个 code point 后加 `…`；adapter 只负责投递、不负责改写业务语义。
- `dispatcher.py` 看到终态且 `notification.pending` 时调用 `adapters/base.py` 的 `notify_human(event_id, task_id, state, brief)`；发送成功后调用 `board.mark_notified(task_id, event_id)` 清除 pending；`DONE`/`BLOCKED_FOR_HUMAN` 各只通知一次。
- 中间状态（`SPEC_READY`/`IN_PROGRESS`/`GATE_CHECKING`/`VERIFYING`）、每次打回、每次复验均不通知人类。
- 适配器接口预留 `ask_decision`（未来“立项确认”等确认点），MVP 自动流程不调用；`adapters/codync_outreach_adapter.py` 是**可选插件**（仅实现 base 接口，core 不 import），只在终态把 `brief` 投递到群；换 Slack/CLI/GitHub Issue 只换适配器。
- 通知失败不回滚状态（`DONE`/`BLOCKED_FOR_HUMAN` 已是事实）；`dispatcher` 记录错误并用同一 `event_id` 重试，适配器按 `event_id` 幂等；重启后 `notification.pending` 仍为 true 时可安全重试。

---

## 9. 评审待确认项（写代码前请拍板）

1. **`UNDECIDABLE (exit 2)` 的去向**：草案为直接 `BLOCKED_FOR_HUMAN`（不消耗自动重试）；另一种是计入失败轮次最多重试 1 次。请确认。
2. **复验失败计入 2 轮熔断**：草案为 Gate 或 Verify 任一非 0（1/2）结束该轮并按失败/不可判定处理；Verify 0 才 `DONE`。是否同意？
3. **Spec 更新与冻结**：草案允许 `SPEC_READY` 阶段更新部分字段（不可改 `workspace`/`task_id`/`created_at`），首次 `DISPATCH` 后按 `spec_sha256` 钉死；改 Spec 需新任务。是否同意？
4. **门禁命令形式**：草案采用 Linux `/bin/sh -c` 字符串 + 退出码归一化（0/1/2 原样；其他非零/超时→BLOCK；启动/基础设施异常→UNDECIDABLE）。是否接受，还是要求 argv 数组？
5. **并行子任务建模**：专家评审指出“2 个独立 task_id”并不等于“一个 Spec 下的并行子任务（父子/fan-in/聚合验收）”。草案暂按独立 task_id 组织；是否需要在 MVP 就引入 `parent_task_id`、子任务集合、fan-in 与聚合 Verify？
6. **通知节点与简报**：原则提“立项确认/异常阻断/最终交差”三节点，MVP 草案只在 `DONE`/`BLOCKED_FOR_HUMAN` 通知，`ask_decision` 仅预留；简报建议 core 生成、adapter 投递、≤150 code point。是否同意？
7. **`board_root` 默认位置**：项目外状态目录 vs 仓库内 `.blackboard/` 且是否提交进 Git？
8. **复验隔离方式**：草案要求协调器用 `git archive` 解包干净树 + 只读 Spec + diff，目录内无 `.git`/黑板；是否接受这个隔离级别，还是需要容器/OS 级隔离？

---

## 10. 与后续实现/验收的对应

本规格通过评审后，`core/board.py` 先实现本文 §3–§8，`board.py` 不实现 LLM/子进程/适配器；对应离线验收路径：

1. 一次 Gate 0 → Verify 0 → `DONE`，仅 1 次终态通知；
2. Gate 1（重试轮次 +1）→ Gate 0 → Verify 0 → `DONE`；
3. 连续 2 轮失败 → `BLOCKED_FOR_HUMAN`，仅 1 次终态通知；
4. 两个无冲突子任务并行执行互不阻塞，各自完成；
5. 额外确定性检查：非法迁移、重复 ID、spec 哈希篡改、历史哈希链/撕裂尾恢复、幂等重放、Verdict 聚合一致性、路径逃逸拒绝、150 code point 简报上限。
````

## 10. 下一步

评审通过并拍板 §9 问题后，再按规格实现 `core/board.py` → `core/circuit_breaker.py` → `core/gate_runner.py` → `core/dispatcher.py`，再写 `adapters/`、`profiles/` 与离线测试（4 条路径 5 秒内完成）。在此之前不写代码。
