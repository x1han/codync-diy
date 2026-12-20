"""High-speed generalized collaboration runner built on existing board pieces."""

from __future__ import annotations

import copy
import inspect
import json
import sys
from pathlib import Path
from typing import Any

from .board import atomic_write_bytes
from .brief import format_brief
from .protocol import verify_lens_self_review_exit2
from .errors import (
    AuthorizationError,
    BoardError,
    IntegrityError,
    InvalidTransition,
    ValidationError,
)
from .gate_runner import GateRunner
from .lenses import (
    DIRECT_PATCH,
    LensRunner,
    PatchApplyError,
    apply_patch_sequence,
    load_review_bundle,
    merge_patch_back,
    patch_branch,
    patch_ident,
    patch_worktree_path,
    review_bundle_path,
    revised_artifact_id,
    validate_patch,
    validate_review_bundle,
)
from .task_control import TaskControlStore
from .team_profile import (
    default_commander,
    load_team_profile,
    role_of,
    validate_identity,
    validate_team_profile,
)
from .validation import (
    EXIT_RESULT_MAP,
    TERMINAL_STATES,
    canonical_bytes,
    sha256_hex,
    validate_artifact,
    validate_id,
    validate_sha256,
    validate_timestamp,
)

PHASE_SCHEMA_VERSION = "1.0.0"
PHASES = (
    "LENS_STARTED",
    "LENS_DONE",
    "PATCHED_WAITING_REGATE",
    "FINALIZED",
)


def _compact_text(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        text = "verification failed"
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


class HighSpeedRunner:
    """Drive a collab-controlled task with lenses and direct-patch recovery."""

    def __init__(
        self,
        board: Any,
        adapter: Any,
        profile: dict | None = None,
        *,
        actor_id: str | None = None,
        boss_active: bool | None = None,
        gate_runner: Any = None,
        control_store: TaskControlStore | None = None,
        lens_runner: LensRunner | None = None,
        max_steps: int = 200,
        clock: Any = None,
        auto_merge_back: bool = False,
        merge_back_target: str | None = None,
    ) -> None:
        if profile is None:
            loaded = load_team_profile()
            assert loaded is not None
            profile = loaded
        self.profile = copy.deepcopy(profile)
        self._runtime = validate_team_profile(self.profile)
        self.board = board
        self.adapter = adapter
        self.actor_id = actor_id
        if actor_id is not None:
            validate_identity(self.profile, actor_id)
        if boss_active is not None and not isinstance(boss_active, bool):
            raise ValidationError("boss_active must be a boolean")
        if not isinstance(auto_merge_back, bool):
            raise ValidationError("auto_merge_back must be a boolean")
        if auto_merge_back and (
            not isinstance(merge_back_target, str) or not merge_back_target.strip()
        ):
            raise ValidationError("merge_back_target is required when auto_merge_back is true")
        self.boss_active = boss_active
        self.auto_merge_back = auto_merge_back
        self.merge_back_target = merge_back_target
        self.clock = clock
        self.control_store = control_store or TaskControlStore(board, clock=clock)
        self.gate_runner = gate_runner or GateRunner(board, actor_id=actor_id)
        self.lens_runner = lens_runner or LensRunner(board, adapter, clock=clock)
        if getattr(adapter, "process_tracker", None) is None:
            adapter.process_tracker = self.control_store
        self.max_steps = max_steps

    def _now(self, now: str | None = None) -> str:
        if now is not None:
            validate_timestamp(now, "now")
            return now
        if self.clock is not None:
            value = self.clock() if callable(self.clock) else self.clock
            return validate_timestamp(value, "clock")
        return self.board._now(None)

    # ------------------------------------------------------------------ feedback

    def _load_feedback(self, task_id: str, state: dict) -> dict | None:
        round_num = state.get("round", 0)
        if not isinstance(round_num, int) or round_num <= 1:
            return None
        prev_round = round_num - 1
        task_dir = Path(self.board.task_dir(task_id))
        task_root = task_dir.resolve()

        # Final artifact of the previous round: last SUBMIT_ARTIFACT or
        # ARTIFACT_REVISED history event that recorded an artifact_id.
        prev_artifact_id = None
        for record in self.board.get_history(task_id):
            if record.get("event") not in ("SUBMIT_ARTIFACT", "ARTIFACT_REVISED"):
                continue
            payload = record.get("payload") or {}
            if payload.get("round") == prev_round and isinstance(
                payload.get("artifact_id"), str
            ):
                prev_artifact_id = payload["artifact_id"]
        if prev_artifact_id is None:
            raise IntegrityError(
                f"previous round {prev_round} artifact is missing for feedback"
            )
        prev_artifact = self.board.get_artifact(task_id, prev_artifact_id)
        workspace = prev_artifact["workspace"]
        previous_artifact = {
            "artifact_id": prev_artifact_id,
            "branch": workspace["branch"],
            "commit_sha": workspace["commit_sha"],
            "repo_root": workspace["repo_root"],
            "base_commit": workspace["base_commit"],
        }

        # Last verdict of the previous round (gate failure or lens/verify block).
        verdict = None
        gate_logs: list[dict] = []
        last_verdict_id = state.get("last_verdict_id")
        if isinstance(last_verdict_id, str) and last_verdict_id:
            raw_verdict = self.board.get_verdict(task_id, last_verdict_id)
            verdict = {
                "verdict_id": raw_verdict["verdict_id"],
                "stage": raw_verdict["stage"],
                "exit_code": raw_verdict["exit_code"],
                "result": raw_verdict["result"],
                "reason": raw_verdict["reason"],
                "checks": copy.deepcopy(raw_verdict["checks"]),
            }
            for check in raw_verdict.get("checks") or []:
                if len(gate_logs) >= 3:
                    break
                if check.get("exit_code") == 0:
                    continue
                handle = check.get("log")
                if not isinstance(handle, dict):
                    continue
                rel_path = handle.get("path")
                if not isinstance(rel_path, str) or not rel_path:
                    continue
                target = (task_dir / rel_path).resolve()
                if target == task_root or not target.is_relative_to(task_root):
                    continue
                if not target.is_file():
                    continue
                data = target.read_bytes()
                actual_sha = sha256_hex(data)
                recorded_sha = handle.get("sha256")
                if isinstance(recorded_sha, str) and recorded_sha:
                    try:
                        validate_sha256(recorded_sha, "log.sha256")
                    except ValidationError as exc:
                        raise IntegrityError(str(exc)) from exc
                    if recorded_sha != actual_sha:
                        raise IntegrityError(
                            f"failed check log hash mismatch for {rel_path}"
                        )
                    log_sha = recorded_sha
                else:
                    log_sha = actual_sha
                tail = data.decode("utf-8", errors="replace")
                if len(tail) > 4000:
                    tail = tail[-4000:]
                gate_logs.append(
                    {
                        "check_id": str(check.get("id") or ""),
                        "exit_code": check.get("exit_code"),
                        "path": rel_path,
                        "sha256": log_sha,
                        "tail": tail,
                    }
                )

        # Review bundle for the previous round, validated against the artifact it
        # actually reviewed (not blindly the final artifact). A stale bundle from
        # an older original artifact after a revised artifact + gate failure is
        # not attached as defects.
        defects: list[dict] = []
        bundle_rel = None
        bundle_sha = None
        bundle_path = review_bundle_path(task_dir, prev_round)
        if bundle_path.is_file():
            bundle = load_review_bundle(task_dir, prev_round, verify_files=True)
            self._validate_profile_bundle(task_id, prev_round, bundle)
            bundle_artifact_id = bundle.get("artifact_id")
            if not isinstance(bundle_artifact_id, str):
                raise IntegrityError("review bundle artifact_id is missing")
            try:
                bundle_artifact = self.board.get_artifact(task_id, bundle_artifact_id)
            except Exception as exc:
                raise IntegrityError(
                    f"review bundle artifact_id is invalid: {exc}"
                ) from exc
            self._validate_bundle_artifact(task_id, bundle, bundle_artifact_id)
            if (
                bundle_artifact_id == previous_artifact["artifact_id"]
                and bundle.get("commit_sha") == previous_artifact["commit_sha"]
                and bundle_artifact["workspace"]["commit_sha"]
                == previous_artifact["commit_sha"]
            ):
                defects = copy.deepcopy(bundle["defects"])
                bundle_rel = bundle_path.resolve().relative_to(task_root).as_posix()
                bundle_sha = sha256_hex(bundle_path.read_bytes())

        feedback_rel = f"collab/round-{round_num:03d}/feedback.json"
        feedback = {
            "defects": defects,
            "bundle_path": bundle_rel,
            "bundle_sha256": bundle_sha,
            "verdict": verdict,
            "gate_logs": gate_logs,
            "previous_artifact": previous_artifact,
            "feedback_path": feedback_rel,
        }
        feedback_file = task_dir / feedback_rel
        atomic_write_bytes(feedback_file, canonical_bytes(feedback))
        feedback["feedback_bundle_sha256"] = sha256_hex(feedback_file.read_bytes())
        return feedback

    # ------------------------------------------------------------------ gate helper

    def _run_gate(self, task_id: str, actor: str) -> dict:
        try:
            parameters = inspect.signature(self.gate_runner.run).parameters
            accepts_actor = "actor_id" in parameters
        except (TypeError, ValueError):
            accepts_actor = False
        if accepts_actor:
            return self.gate_runner.run(task_id, actor_id=actor)
        return self.gate_runner.run(task_id)

    # ------------------------------------------------------------------ phase files

    def _phase_dir(self, task_id: str, round_num: int) -> Path:
        return (
            Path(self.board.task_dir(task_id))
            / "collab"
            / f"round-{round_num:03d}"
        )

    def _read_phase(self, task_id: str, round_num: int) -> dict | None:
        path = self._phase_dir(task_id, round_num) / "phase.json"
        if not path.is_file():
            return None
        try:
            phase = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise IntegrityError(f"round phase file is not valid JSON: {exc}") from exc
        if not isinstance(phase, dict):
            raise IntegrityError("round phase file is not an object")
        if phase.get("schema_version") != PHASE_SCHEMA_VERSION:
            raise IntegrityError("round phase schema_version mismatch")
        if phase.get("task_id") != task_id:
            raise IntegrityError("round phase task_id mismatch")
        if phase.get("round") != round_num:
            raise IntegrityError("round phase round mismatch")
        if phase.get("phase") not in PHASES:
            raise IntegrityError("round phase value is invalid")
        if not isinstance(phase.get("artifact_id"), str):
            raise IntegrityError("round phase artifact_id is missing")
        return phase

    def _write_phase(self, task_id: str, round_num: int, phase: dict) -> None:
        path = self._phase_dir(task_id, round_num) / "phase.json"
        atomic_write_bytes(path, canonical_bytes(phase))

    def _start_phase(
        self, task_id: str, round_num: int, artifact_id: str, phase_name: str = "LENS_STARTED"
    ) -> dict:
        now_str = self._now()
        phase = {
            "schema_version": PHASE_SCHEMA_VERSION,
            "task_id": task_id,
            "round": round_num,
            "artifact_id": artifact_id,
            "phase": phase_name,
            "bundle_path": None,
            "bundle_sha256": None,
            "revised_artifact_id": None,
            "revise_reason": None,
            "created_at": now_str,
            "updated_at": now_str,
        }
        self._write_phase(task_id, round_num, phase)
        return phase

    def _update_phase(self, task_id: str, round_num: int, current_phase: dict, **updates: Any) -> dict:
        updated = copy.deepcopy(current_phase)
        updated.update(updates)
        updated["updated_at"] = self._now()
        self._write_phase(task_id, round_num, updated)
        return updated

    def _finish_phase(self, task_id: str, round_num: int, phase: dict) -> dict:
        return self._update_phase(task_id, round_num, phase, phase="FINALIZED")

    # ------------------------------------------------------------------ runner

    def run(self, task_id: str) -> dict:
        validate_id(task_id, "task_id")
        initial_state = self.board.get_task(task_id)
        if self.board.is_task_cancelled(task_id):
            return initial_state
        if not self.control_store.exists(task_id):
            commander = (
                self.actor_id
                if self.actor_id is not None
                else default_commander(self.profile)
            )
            self.control_store.initialize(
                task_id,
                commander_id=commander,
                profile=self.profile,
                boss_active=True if self.boss_active is None else self.boss_active,
                now=self._now(),
            )
        control = self.control_store.get(task_id)
        if self.actor_id is not None:
            actor = self.actor_id
        else:
            actor = control["commander_id"]
        if self.boss_active is not None and control["status"] == "ACTIVE":
            if control["boss_active"] != self.boss_active:
                self.control_store.set_boss_active(
                    task_id,
                    self.boss_active,
                    actor_id=actor,
                    profile=self.profile,
                    now=self._now(),
                )
                control = self.control_store.get(task_id)
        state = self.board.get_task(task_id)
        steps = 0
        while True:
            steps += 1
            if steps > self.max_steps:
                raise BoardError(f"max_steps exceeded while driving {task_id}")
            control = self.control_store.get(task_id)
            if self.board.is_task_cancelled(task_id) or control["status"] == "CANCELLED":
                return self.board.get_task(task_id)
            if actor != control["commander_id"]:
                raise AuthorizationError(
                    f"actor {actor!r} is no longer the commander "
                    f"(current {control['commander_id']!r})"
                )
            if role_of(self.profile, actor) not in ("admin", "lead"):
                raise AuthorizationError(f"actor {actor!r} is not admin or lead")
            state = self.board.get_task(task_id)
            if self.board.is_task_cancelled(task_id):
                return state
            synced = self.control_store.sync_from_board(task_id, state)
            if synced is not None:
                control = synced
            if control["status"] == "CANCELLED":
                return state
            if control["status"] != "ACTIVE" and state["state"] not in TERMINAL_STATES:
                raise IntegrityError("control is terminal but board state is not terminal")
            current = state["state"]
            if current in TERMINAL_STATES:
                result = self._finish_and_notify_once(task_id, state, actor)
                return self._terminal_result(task_id, result)
            if current == "SPEC_READY":
                self.control_store.authorize_dispatch(task_id, actor, self.profile)
                state = self.board.dispatch(task_id, actor_id=actor)
                continue
            if current == "IN_PROGRESS":
                spec = self.board.get_spec(task_id)
                developer_state = copy.deepcopy(state)
                feedback = self._load_feedback(task_id, state)
                if feedback is not None:
                    developer_state["feedback"] = feedback
                artifact = self.adapter.spawn_subagent(
                    "developer",
                    task=task_id,
                    state=developer_state,
                    attempt_id=state["active_attempt_id"],
                    sandbox_dir=None,
                    spec=copy.deepcopy(spec),
                    artifact=None,
                )
                if artifact is None:
                    state = self.board.get_task(task_id)
                    continue
                state = self.board.submit_artifact(
                    task_id,
                    artifact,
                    actor_id=actor,
                    feedback_bundle_sha256=(
                        feedback.get("feedback_bundle_sha256")
                        if feedback is not None
                        else None
                    ),
                )
                continue
            if current == "GATE_CHECKING":
                state = self._run_gate(task_id, actor)
                continue
            if current == "VERIFYING":
                state = self._run_verify_phase(task_id, state, actor)
                continue
            raise BoardError(f"unknown task state: {current}")

    # ------------------------------------------------------------------ verification phase

    def _verify_verdict_with_lens_checks(
        self,
        task_id: str,
        state: dict,
        bundle: dict,
        *,
        exit_code: int,
        reason: str,
        actor: str,
        extra_check: dict | None = None,
    ) -> dict:
        task_dir = Path(self.board.task_dir(task_id))
        used_ids: set[str] = set()

        def unique_id(raw: str, idx: int) -> str:
            base = raw if raw else f"lens-{idx}"
            if len(base) > 128:
                base = base[:120] + f"-{idx}"
            candidate = base
            if candidate in used_ids:
                candidate = f"{base[:110]}-{idx}"
            while candidate in used_ids:
                candidate = f"{candidate[:120]}-{idx}"
            used_ids.add(candidate)
            return candidate

        checks: list[dict] = []
        for idx, entry in enumerate(bundle["lenses"]):
            role_id = entry["role_id"]
            entry_exit = entry["exit_code"]
            check: dict[str, Any] = {
                "id": unique_id(role_id, idx),
                "exit_code": entry_exit,
            }
            if entry_exit != 0:
                detail = []
                for defect in bundle["defects"][:2]:
                    detail.append(f"{defect['rule_id']}: {defect['summary']}")
                suffix = ("; " + "; ".join(detail)) if detail else ""
                check["reason"] = _compact_text(
                    f"lens {role_id} exited {entry_exit}{suffix}", 1000
                )
            else:
                check["reason"] = _compact_text(f"lens {role_id} passed", 1000)
            output_handle = entry["output"]
            check["log"] = {
                "path": output_handle["path"],
                "sha256": output_handle["sha256"],
            }
            checks.append(check)
        if extra_check is not None:
            extra = copy.deepcopy(extra_check)
            extra["id"] = unique_id(extra["id"], len(checks))
            checks.append(extra)
        if any(c["exit_code"] == 2 for c in checks):
            ordered = [c for c in checks if c["exit_code"] == 2]
            ordered += [c for c in checks if c["exit_code"] != 2]
            checks = ordered
        now_str = self._now()
        attempt_id = state["active_attempt_id"]
        artifact_id = state["active_artifact_id"]
        verdict_id = "v-verify-" + sha256_hex(
            f"{task_id}|{attempt_id}|{artifact_id}|{now_str}|{exit_code}"
        )[:20]
        producer_session_id = bundle.get("producer_session_id")
        if not isinstance(producer_session_id, str) or not producer_session_id:
            producer_session_id = "lens-bundle-" + sha256_hex(
                canonical_bytes(bundle)
            )[:16]
        verdict = {
            "schema_version": "1.0.0",
            "verdict_id": verdict_id,
            "task_id": task_id,
            "artifact_id": artifact_id,
            "attempt_id": attempt_id,
            "round": state["round"],
            "stage": "verify",
            "exit_code": exit_code,
            "result": EXIT_RESULT_MAP[exit_code],
            "reason": _compact_text(reason, 4000),
            "produced_by": "independent_subagent",
            "producer_session_id": producer_session_id,
            "created_at": now_str,
            "checks": checks,
        }
        return self.board.record_verdict(
            task_id, verdict, actor_id=actor, now=now_str
        )

    def _validate_profile_bundle(
        self, task_id: str, round_num: int, bundle: dict
    ) -> None:
        if bundle.get("task_id") != task_id or bundle.get("round") != round_num:
            raise IntegrityError("review bundle identity mismatch")
        expected = {
            lens["id"]: lens["mode"] for lens in self._runtime["lenses"]
        }
        entries = bundle.get("lenses")
        if not isinstance(entries, list):
            raise IntegrityError("review bundle lenses are missing")
        actual: dict[str, str] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                raise IntegrityError("review bundle lens entry is invalid")
            role_id = entry.get("role_id")
            if not isinstance(role_id, str) or role_id in actual:
                raise IntegrityError("review bundle lens entry is invalid")
            actual[role_id] = entry.get("mode")
        if actual != expected:
            raise IntegrityError(
                "review bundle lenses do not match the team profile"
            )

    def _validate_bundle_artifact(
        self, task_id: str, bundle: dict, expected_artifact_id: str
    ) -> dict:
        if bundle.get("artifact_id") != expected_artifact_id:
            raise IntegrityError(
                f"bundle artifact_id does not match {expected_artifact_id}"
            )
        artifact = self.board.get_artifact(task_id, expected_artifact_id)
        lens_bots = {lens["id"]: lens["bot"] for lens in self._runtime["lenses"]}
        producer = artifact.get("producer")
        task_dir = Path(self.board.task_dir(task_id))
        for entry in bundle.get("lenses") or []:
            if not isinstance(entry, dict):
                continue
            bot = lens_bots.get(entry.get("role_id"))
            if isinstance(bot, str) and bot == producer:
                if entry.get("exit_code") != 2 or not verify_lens_self_review_exit2(
                    entry, task_dir
                ):
                    raise IntegrityError(
                        "review bundle lens bot equals artifact producer (self-review)"
                    )
        workspace = artifact["workspace"]
        if bundle.get("commit_sha") != workspace["commit_sha"]:
            raise IntegrityError(
                "bundle commit_sha does not match the reviewed artifact"
            )
        try:
            archive = LensRunner._archive(
                workspace["repo_root"], workspace["commit_sha"]
            )
        except Exception as exc:
            raise IntegrityError(
                f"cannot verify reviewed artifact snapshot: {exc}"
            ) from exc
        if bundle.get("snapshot_sha256") != sha256_hex(archive):
            raise IntegrityError(
                "bundle snapshot_sha256 does not match the reviewed artifact"
            )
        return artifact

    def _load_phase_bundle(self, task_id: str, round_num: int, phase: dict) -> dict:
        task_dir = Path(self.board.task_dir(task_id))
        bundle_file = review_bundle_path(task_dir, round_num)
        if phase.get("bundle_path"):
            candidate = (task_dir / phase["bundle_path"]).resolve()
            task_resolved = task_dir.resolve()
            if candidate != task_resolved and not candidate.is_relative_to(task_resolved):
                raise IntegrityError("phase bundle_path escapes the task directory")
            bundle_file = candidate
        if not bundle_file.is_file():
            raise IntegrityError(
                f"phase bundle is missing for round {round_num}: {bundle_file}"
            )
        if not phase.get("bundle_sha256"):
            raise IntegrityError("phase bundle sha256 binding is missing")
        if sha256_hex(bundle_file.read_bytes()) != phase["bundle_sha256"]:
            raise IntegrityError("phase bundle sha256 mismatch")
        bundle = load_review_bundle(
            task_dir,
            round_num,
            verify_files=True,
            bundle_path=bundle_file,
        )
        self._validate_profile_bundle(task_id, round_num, bundle)
        return bundle

    def _augment_bundle(
        self,
        task_id: str,
        round_num: int,
        bundle: dict,
        new_defects: list[dict],
        phase: dict,
    ) -> dict:
        if not new_defects:
            return bundle
        task_dir = Path(self.board.task_dir(task_id))
        updated = copy.deepcopy(bundle)
        updated["defects"].extend(copy.deepcopy(new_defects))
        validate_review_bundle(
            updated, task_dir=task_dir, expected_round=round_num
        )
        bundle_file = review_bundle_path(task_dir, round_num)
        atomic_write_bytes(bundle_file, canonical_bytes(updated))
        self._update_phase(
            task_id,
            round_num,
            phase,
            bundle_path=f"reviews/round-{round_num:03d}/bundle.json",
            bundle_sha256=sha256_hex(bundle_file.read_bytes()),
        )
        return updated

    def _run_verify_phase(self, task_id: str, state: dict, actor: str) -> dict:
        round_num = state["round"]
        artifact_id = state["active_artifact_id"]
        task_dir = Path(self.board.task_dir(task_id))
        spec = self.board.get_spec(task_id)
        phase = self._read_phase(task_id, round_num)

        if phase is not None and phase["phase"] == "PATCHED_WAITING_REGATE":
            original_id = phase["artifact_id"]
            revised_id = phase.get("revised_artifact_id")
            if artifact_id == original_id:
                phase_dir = self._phase_dir(task_id, round_num)
                revised_path = phase_dir / "revised-artifact.json"
                if not revised_path.is_file():
                    raise IntegrityError(
                        "phase PATCHED_WAITING_REGATE is missing revised-artifact.json"
                    )
                try:
                    revised = json.loads(revised_path.read_text(encoding="utf-8"))
                    validate_artifact(revised)
                except Exception as exc:
                    raise IntegrityError(
                        f"revised artifact is invalid: {exc}"
                    ) from exc
                if revised["task_id"] != task_id or revised["round"] != round_num:
                    raise IntegrityError("revised artifact identity mismatch")
                if revised_id and revised["artifact_id"] != revised_id:
                    raise IntegrityError("revised artifact id mismatch")
                reason = phase.get("revise_reason") or "apply direct lens patches"
                return self.board.revise_artifact(
                    task_id, revised, reason=reason, actor_id=actor
                )
            if revised_id and artifact_id == revised_id:
                bundle = self._load_phase_bundle(task_id, round_num, phase)
                if bundle["status"] != "PASS" or any(
                    entry["exit_code"] != 0 for entry in bundle["lenses"]
                ):
                    raise IntegrityError(
                        "revised artifact re-gate requires a passing lens bundle"
                    )
                self._validate_bundle_artifact(
                    task_id, bundle, phase["artifact_id"]
                )
                new_state = self._verify_verdict_with_lens_checks(
                    task_id,
                    state,
                    bundle,
                    exit_code=0,
                    reason="direct lens patches applied and re-gate passed",
                    actor=actor,
                )
                self._finish_phase(task_id, round_num, phase)
                return new_state
            raise IntegrityError(
                "phase PATCHED_WAITING_REGATE does not match the active artifact"
            )

        if phase is not None and phase["artifact_id"] != artifact_id:
            raise IntegrityError(
                "round phase artifact_id does not match the active artifact"
            )

        if phase is None:
            original_artifact = self.board.get_artifact(task_id, artifact_id)
            bundle_file = review_bundle_path(task_dir, round_num)
            if bundle_file.is_file():
                bundle = load_review_bundle(task_dir, round_num, verify_files=True)
                self._validate_profile_bundle(task_id, round_num, bundle)
                self._validate_bundle_artifact(task_id, bundle, artifact_id)
                phase = self._start_phase(task_id, round_num, artifact_id, "LENS_DONE")
                phase = self._update_phase(
                    task_id,
                    round_num,
                    phase,
                    bundle_path=f"reviews/round-{round_num:03d}/bundle.json",
                    bundle_sha256=sha256_hex(bundle_file.read_bytes()),
                )
            else:
                phase = self._start_phase(task_id, round_num, artifact_id, "LENS_STARTED")
                bundle = self.lens_runner.run(
                    task_id,
                    state,
                    spec,
                    original_artifact,
                    self._runtime["lenses"],
                )
                phase = self._update_phase(
                    task_id,
                    round_num,
                    phase,
                    phase="LENS_DONE",
                    bundle_path=f"reviews/round-{round_num:03d}/bundle.json",
                    bundle_sha256=sha256_hex(bundle_file.read_bytes()),
                )
        elif phase["phase"] == "LENS_STARTED":
            bundle_file = review_bundle_path(task_dir, round_num)
            if bundle_file.is_file():
                bundle = load_review_bundle(task_dir, round_num, verify_files=True)
                self._validate_profile_bundle(task_id, round_num, bundle)
                self._validate_bundle_artifact(task_id, bundle, artifact_id)
            else:
                original_artifact = self.board.get_artifact(task_id, artifact_id)
                bundle = self.lens_runner.run(
                    task_id,
                    state,
                    spec,
                    original_artifact,
                    self._runtime["lenses"],
                )
            phase = self._update_phase(
                task_id,
                round_num,
                phase,
                phase="LENS_DONE",
                bundle_path=f"reviews/round-{round_num:03d}/bundle.json",
                bundle_sha256=sha256_hex(bundle_file.read_bytes()),
            )
        else:
            bundle = self._load_phase_bundle(task_id, round_num, phase)
            self._validate_bundle_artifact(task_id, bundle, artifact_id)
        return self._process_bundle_outcome(
            task_id, state, spec, bundle, phase, actor
        )

    def _process_bundle_outcome(
        self,
        task_id: str,
        state: dict,
        spec: dict,
        bundle: dict,
        phase: dict,
        actor: str,
    ) -> dict:
        round_num = state["round"]
        task_dir = Path(self.board.task_dir(task_id))
        lenses = bundle["lenses"]
        any_exit2 = any(entry["exit_code"] == 2 for entry in lenses)
        any_exit1 = any(entry["exit_code"] == 1 for entry in lenses)
        if any_exit2:
            reason_parts = [
                f"lens {e['role_id']} undecidable" for e in lenses if e["exit_code"] == 2
            ]
            defects = bundle["defects"]
            if defects:
                reason_parts.append(
                    "; ".join(
                        f"{d['rule_id']}: {d['summary']}" for d in defects[:3]
                    )
                )
            new_state = self._verify_verdict_with_lens_checks(
                task_id,
                state,
                bundle,
                exit_code=2,
                reason=" | ".join(reason_parts) or "lens review undecidable",
                actor=actor,
            )
            self._finish_phase(task_id, round_num, phase)
            return new_state
        if any_exit1:
            reason_parts = [
                f"lens {e['role_id']} blocked" for e in lenses if e["exit_code"] == 1
            ]
            defects = bundle["defects"]
            if defects:
                reason_parts.append(
                    "; ".join(
                        f"{d['rule_id']}: {d['summary']}" for d in defects[:3]
                    )
                )
            new_state = self._verify_verdict_with_lens_checks(
                task_id,
                state,
                bundle,
                exit_code=1,
                reason=" | ".join(reason_parts) or "lens review blocked",
                actor=actor,
            )
            self._finish_phase(task_id, round_num, phase)
            return new_state

        # All lenses passed. Collect and validate direct patches.
        lens_cfg_by_id = {lens["id"]: lens for lens in self._runtime["lenses"]}
        patches: list[str] = []
        patch_entries: list[tuple[dict, dict]] = []
        boundary_defects: list[dict] = []
        frozen_globs = list(spec["frozen_boundaries"]["paths"])
        for entry in lenses:
            if entry["mode"] != DIRECT_PATCH or entry["patch"] is None:
                continue
            patch_rel = entry["patch"]["path"]
            patch_file = task_dir / patch_rel
            patch_text = patch_file.read_text(encoding="utf-8")
            lens_cfg = lens_cfg_by_id.get(entry["role_id"])
            if lens_cfg is None:
                boundary_defects.append(
                    {
                        "file": "spec.json",
                        "line": 1,
                        "rule_id": "lens-invalid-output",
                        "summary": f"lens {entry['role_id']} is not in the team profile",
                        "repro_cmd": "",
                    }
                )
                continue
            result = validate_patch(
                patch_text,
                allowed_patch_globs=lens_cfg["allowed_patch_globs"],
                frozen_globs=frozen_globs,
            )
            if result["errors"]:
                for error in result["errors"]:
                    file_guess = "spec.json"
                    matched_path = None
                    for candidate in result["paths"]:
                        if candidate in error:
                            matched_path = candidate
                            break
                    if matched_path is not None:
                        file_guess = matched_path
                    elif result["paths"]:
                        file_guess = result["paths"][0]
                    boundary_defects.append(
                        {
                            "file": file_guess,
                            "line": 1,
                            "rule_id": "patch-boundary-violation",
                            "summary": _compact_text(error, 1000),
                            "repro_cmd": "",
                        }
                    )
                continue
            patches.append(patch_text)
            patch_entries.append((entry, lens_cfg))
        if boundary_defects:
            bundle = self._augment_bundle(
                task_id, round_num, bundle, boundary_defects, phase
            )
            phase = self._read_phase(task_id, round_num) or phase
            bundle_file = review_bundle_path(task_dir, round_num)
            bundle_rel = bundle_file.resolve().relative_to(task_dir.resolve()).as_posix()
            bundle_sha = sha256_hex(bundle_file.read_bytes())
            extra_check = {
                "id": "patch-boundary",
                "exit_code": 1,
                "reason": _compact_text(boundary_defects[0]["summary"], 1000),
                "log": {"path": bundle_rel, "sha256": bundle_sha},
            }
            new_state = self._verify_verdict_with_lens_checks(
                task_id,
                state,
                bundle,
                exit_code=1,
                reason="patch boundary validation failed: "
                + "; ".join(d["summary"] for d in boundary_defects[:3]),
                actor=actor,
                extra_check=extra_check,
            )
            self._finish_phase(task_id, round_num, phase)
            return new_state

        if not patches:
            new_state = self._verify_verdict_with_lens_checks(
                task_id,
                state,
                bundle,
                exit_code=0,
                reason=f"all {len(lenses)} lenses passed",
                actor=actor,
            )
            self._finish_phase(task_id, round_num, phase)
            return new_state

        # Direct patches present: apply deterministically, commit once, revise.
        original_artifact = self.board.get_artifact(
            task_id, state["active_artifact_id"]
        )
        workspace = original_artifact["workspace"]
        repo_root = spec["workspace"]["repo_root"]
        apply_base = workspace["commit_sha"]
        diff_base = spec["workspace"]["base_commit"]
        ident = patch_ident(self.board.root, repo_root, task_id)
        revised_id = revised_artifact_id(ident, round_num)
        branch = patch_branch(ident, round_num)
        worktree = patch_worktree_path(ident, round_num)
        try:
            applied = apply_patch_sequence(
                repo_root,
                apply_base,
                patches,
                branch=branch,
                worktree_path=worktree,
                actor=actor,
                diff_base_commit=diff_base,
            )
        except PatchApplyError as exc:
            defect = {
                "file": "spec.json",
                "line": 1,
                "rule_id": "patch-apply-error",
                "summary": _compact_text(str(exc), 1000),
                "repro_cmd": "",
            }
            bundle = self._augment_bundle(
                task_id, round_num, bundle, [defect], phase
            )
            phase = self._read_phase(task_id, round_num) or phase
            bundle_file = review_bundle_path(task_dir, round_num)
            bundle_rel = bundle_file.resolve().relative_to(task_dir.resolve()).as_posix()
            bundle_sha = sha256_hex(bundle_file.read_bytes())
            extra_check = {
                "id": "patch-apply",
                "exit_code": 1,
                "reason": _compact_text(str(exc), 1000),
                "log": {"path": bundle_rel, "sha256": bundle_sha},
            }
            new_state = self._verify_verdict_with_lens_checks(
                task_id,
                state,
                bundle,
                exit_code=1,
                reason=f"direct patch apply failed: {exc}",
                actor=actor,
                extra_check=extra_check,
            )
            self._finish_phase(task_id, round_num, phase)
            return new_state

        revised = {
            "schema_version": "1.0.0",
            "artifact_id": revised_id,
            "task_id": task_id,
            "round": round_num,
            "producer": "collab-lens-patch",
            "workspace": {
                "repo_root": spec["workspace"]["repo_root"],
                "base_commit": spec["workspace"]["base_commit"],
                "branch": branch,
                "commit_sha": applied["commit_sha"],
            },
            "changed_files": applied["changed_files"],
            "summary": f"direct lens patch revision ({len(patches)} patch(es))",
            "artifacts": [],
            "created_at": self._now(),
        }
        validate_artifact(revised)
        phase_dir = self._phase_dir(task_id, round_num)
        atomic_write_bytes(
            phase_dir / "revised-artifact.json", canonical_bytes(revised)
        )
        reason = f"apply {len(patches)} direct lens patch(es)"
        phase = self._update_phase(
            task_id,
            round_num,
            phase,
            phase="PATCHED_WAITING_REGATE",
            revised_artifact_id=revised_id,
            revise_reason=reason,
        )
        return self.board.revise_artifact(
            task_id, revised, reason=reason, actor_id=actor
        )

    # ------------------------------------------------------------------ terminal notification

    def _terminal_result(self, task_id: str, state: dict) -> dict:
        """Attach final artifact refs; perform merge-back only when caller opted in."""
        if state.get("state") != "DONE":
            return state
        active_id = state.get("active_artifact_id")
        refs = None
        if isinstance(active_id, str) and active_id:
            try:
                artifact = self.board.get_artifact(task_id, active_id)
            except Exception:
                artifact = None
            if isinstance(artifact, dict):
                workspace = artifact.get("workspace") or {}
                refs = {
                    "artifact_id": active_id,
                    "commit_sha": workspace.get("commit_sha"),
                    "branch": workspace.get("branch"),
                    "repo_root": workspace.get("repo_root"),
                }
        result = copy.deepcopy(state)
        if refs is not None:
            result["final_artifact"] = refs
        if self.auto_merge_back and refs and refs.get("branch"):
            result["merge_back"] = merge_patch_back(
                refs["repo_root"],
                refs["branch"],
                target_branch=self.merge_back_target,
                commit_sha=refs.get("commit_sha"),
            )
        return result

    def _task_title(self, task_id: str) -> str | None:
        try:
            spec = self.board.get_spec(task_id)
        except Exception:
            return None
        if isinstance(spec, dict):
            title = spec.get("title")
            if isinstance(title, str) and title.strip():
                return title
        return None

    def _task_short_sha(self, task_id: str, state: dict) -> str | None:
        refs = state.get("final_artifact")
        if isinstance(refs, dict):
            commit = refs.get("commit_sha")
            if isinstance(commit, str) and commit:
                return commit
        active_id = state.get("active_artifact_id")
        if isinstance(active_id, str) and active_id:
            try:
                artifact = self.board.get_artifact(task_id, active_id)
            except Exception:
                artifact = None
            if isinstance(artifact, dict):
                workspace = artifact.get("workspace")
                if isinstance(workspace, dict):
                    commit = workspace.get("commit_sha")
                    if isinstance(commit, str) and commit:
                        return commit
        spec_sha = state.get("spec_sha256")
        if isinstance(spec_sha, str) and spec_sha:
            return spec_sha
        return None

    def _finish_and_notify_once(
        self, task_id: str, state: dict, actor: str
    ) -> dict:
        if self.board.is_task_cancelled(task_id):
            return state
        control = self.control_store.get(task_id)
        if control["status"] == "CANCELLED":
            return state
        if state["state"] not in TERMINAL_STATES:
            return state
        notification = state.get("notification")
        if not isinstance(notification, dict) or not notification.get("pending"):
            return state
        event_id = notification["event_id"]
        terminal_actor = control.get("terminal_commander_id") or control["commander_id"]
        max_chars = self._runtime["governance"]["terminal_brief_max_chars"]
        reason = (
            state.get("blocked_reason")
            if state["state"] == "BLOCKED_FOR_HUMAN"
            else None
        )
        brief = format_brief(
            state["state"],
            task_id,
            reason,
            title=self._task_title(task_id),
            commit_sha=self._task_short_sha(task_id, state),
            max_chars=max_chars,
        )
        try:
            self.adapter.notify_human(event_id, task_id, copy.deepcopy(state), brief)
        except Exception as exc:
            print(
                f"agent-blackboard: notification delivery failed for {task_id} "
                f"event {event_id}: {exc}",
                file=sys.stderr,
            )
            return state
        try:
            new_state = self.board.mark_notified(
                task_id, event_id, actor_id=terminal_actor, now=self._now()
            )
        except Exception as exc:
            print(
                f"agent-blackboard: mark_notified failed for {task_id} "
                f"event {event_id}: {exc}",
                file=sys.stderr,
            )
            return state
        try:
            self.control_store.mark_terminal_notified(
                task_id, event_id, actor_id=terminal_actor, now=self._now()
            )
        except Exception as exc:
            print(
                f"agent-blackboard: control terminal notification sync failed for "
                f"{task_id} event {event_id}: {exc}",
                file=sys.stderr,
            )
        return new_state


def run_high_speed_task(
    board: Any,
    adapter: Any,
    profile: dict | None = None,
    task_id: str | None = None,
    *,
    spec: dict | None = None,
    **kwargs: Any,
) -> dict:
    if task_id is None:
        if spec is None:
            raise ValidationError("task_id or spec is required")
        created = board.create_task(spec)
        task_id = created["task_id"]
    runner = HighSpeedRunner(board, adapter, profile=profile, **kwargs)
    return runner.run(task_id)
