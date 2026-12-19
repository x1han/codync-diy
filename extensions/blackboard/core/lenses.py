"""Generalized lens review: strict outputs, patch utilities, and LensRunner."""

from __future__ import annotations

import ast
import copy
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .board import atomic_write_bytes
from .errors import BoardError, InvalidTransition, ValidationError
from .gate_runner import parse_name_status_z
from .validation import (
    EXIT_RESULT_MAP,
    canonical_bytes,
    glob_match,
    sha256_hex,
    validate_artifact,
    validate_glob_pattern,
    validate_git_sha,
    validate_id,
    validate_repo_path,
    validate_sha256,
    validate_spec,
    validate_timestamp,
)

VERDICT_ONLY = "VERDICT_ONLY"
DIRECT_PATCH = "DIRECT_PATCH"
LENS_MODES = (VERDICT_ONLY, DIRECT_PATCH)
REVIEW_BUNDLE_SCHEMA_VERSION = "1.0.0"

DEFECT_KEYS = ("file", "line", "rule_id", "summary", "repro_cmd")
LENS_OUTPUT_KEYS = ("role_id", "exit_code", "defects", "patch_diff", "session_id")
FORBIDDEN_PATCH_COMPONENTS = frozenset({".git", ".agent-blackboard"})

COMMIT_CONFIG_ARGS = [
    "-c",
    "user.name=agent-blackboard",
    "-c",
    "user.email=agent-blackboard@example.invalid",
    "-c",
    "commit.gpgsign=false",
]


class PatchError(BoardError):
    """Base error for patch derivation/application."""


class PatchMergeError(PatchError, ValidationError):
    """Structured failure while explicitly merging or garbage-collecting patch branches."""

    def __init__(self, reason: str, *, stage: str = "merge-back") -> None:
        super().__init__(reason)
        self.reason = reason
        self.stage = stage


class PatchApplyError(PatchError, ValidationError):
    """Structured failure while checking/applying/committing a patch sequence."""

    def __init__(
        self,
        reason: str,
        *,
        stage: str = "apply",
        patch_index: int | None = None,
        returncode: int | None = None,
        stderr: str = "",
        patch_paths: list[str] | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.stage = stage
        self.patch_index = patch_index
        self.returncode = returncode
        self.stderr = stderr
        self.patch_paths = list(patch_paths or [])


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _fail(field: str, message: str) -> None:
    raise ValidationError(f"{field}: {message}")


def _check_keys(
    obj: dict,
    field: str,
    *,
    required: tuple[str, ...],
    optional: tuple[str, ...] = (),
) -> None:
    allowed = set(required) | set(optional)
    unknown = sorted(set(obj.keys()) - allowed)
    if unknown:
        _fail(field, f"unknown field(s): {', '.join(unknown)}")
    missing = [key for key in required if key not in obj]
    if missing:
        _fail(field, f"missing required field(s): {', '.join(missing)}")


def _nonempty_str(value: Any, field: str, max_len: int = 4000) -> str:
    if not isinstance(value, str) or value == "" or value.strip() == "":
        _fail(field, "must be a non-empty string")
    if len(value) > max_len:
        _fail(field, f"must be at most {max_len} characters")
    return value


def _compact(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        text = "lens failed"
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def _safe_identifier(value: Any, field: str, max_len: int = 200) -> str:
    text = _nonempty_str(value, field, max_len)
    if (
        text in (".", "..")
        or "/" in text
        or "\\" in text
        or any(
            ch.isspace() or ord(ch) < 32 or ord(ch) == 0x7F
            for ch in text
        )
    ):
        _fail(
            field,
            "must be a safe identifier without path separators, whitespace, "
            "or control characters",
        )
    return text


def _safe_name(value: str) -> str:
    cleaned = "".join(
        ch if ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-" else "-"
        for ch in value
    )
    return cleaned or "lens"


# ---------------------------------------------------------------------- validation


def validate_role_lens(lens: Any) -> dict:
    if not isinstance(lens, dict):
        _fail("lens", "must be an object")
    _check_keys(
        lens,
        "lens",
        required=("id", "bot", "mode", "scope_globs", "allowed_patch_globs"),
        optional=("rubric_path",),
    )
    _safe_identifier(lens["id"], "lens.id", 200)
    _safe_identifier(lens["bot"], "lens.bot", 200)
    mode = lens["mode"]
    if mode not in LENS_MODES:
        _fail("lens.mode", "must be VERDICT_ONLY or DIRECT_PATCH")
    for key, allow_empty in (("scope_globs", False), ("allowed_patch_globs", True)):
        globs = lens[key]
        if not isinstance(globs, list):
            _fail(f"lens.{key}", "must be an array")
        if not allow_empty and len(globs) == 0:
            _fail(f"lens.{key}", "must not be empty")
        if len(globs) > 128:
            _fail(f"lens.{key}", "must have at most 128 items")
        seen: set[str] = set()
        for idx, pattern in enumerate(globs):
            validate_glob_pattern(pattern, f"lens.{key}[{idx}]")
            if pattern in seen:
                _fail(f"lens.{key}", "items must be unique")
            seen.add(pattern)
    if mode == VERDICT_ONLY and lens["allowed_patch_globs"]:
        _fail("lens.allowed_patch_globs", "must be empty for VERDICT_ONLY lenses")
    if mode == DIRECT_PATCH and not lens["allowed_patch_globs"]:
        _fail(
            "lens.allowed_patch_globs",
            "must not be empty for DIRECT_PATCH lenses",
        )
    if "rubric_path" in lens:
        validate_repo_path(lens["rubric_path"], "lens.rubric_path")
    return lens


def validate_defect(defect: Any) -> dict:
    if not isinstance(defect, dict):
        _fail("defect", "must be an object")
    _check_keys(
        defect,
        "defect",
        required=DEFECT_KEYS,
    )
    validate_repo_path(defect["file"], "defect.file")
    if not _is_int(defect["line"]) or defect["line"] < 1:
        _fail("defect.line", "must be an integer >= 1")
    _nonempty_str(defect["rule_id"], "defect.rule_id", 200)
    _nonempty_str(defect["summary"], "defect.summary", 2000)
    if not isinstance(defect["repro_cmd"], str):
        _fail("defect.repro_cmd", "must be a string")
    if len(defect["repro_cmd"]) > 2000:
        _fail("defect.repro_cmd", "must be at most 2000 characters")
    return defect


def validate_lens_output(output: Any, lens: dict | str | None = None) -> dict:
    if not isinstance(output, dict):
        _fail("lens_output", "must be an object")
    _check_keys(output, "lens_output", required=LENS_OUTPUT_KEYS)
    role_id = _safe_identifier(output["role_id"], "lens_output.role_id", 200)
    exit_code = output["exit_code"]
    if not _is_int(exit_code) or exit_code not in (0, 1, 2):
        _fail("lens_output.exit_code", "must be 0, 1 or 2")
    defects = output["defects"]
    if not isinstance(defects, list) or len(defects) > 1000:
        _fail("lens_output.defects", "must be an array of at most 1000 defects")
    for idx, defect in enumerate(defects):
        validate_defect(defect)
    patch_diff = output["patch_diff"]
    if not isinstance(patch_diff, str):
        _fail("lens_output.patch_diff", "must be a string")
    _nonempty_str(output["session_id"], "lens_output.session_id", 200)
    if lens is not None:
        if isinstance(lens, str):
            expected_id = lens
            mode = None
        else:
            lens = validate_role_lens(lens)
            expected_id = lens["id"]
            mode = lens["mode"]
        if role_id != expected_id:
            _fail("lens_output.role_id", "must match the lens id")
        if mode == VERDICT_ONLY and patch_diff != "":
            _fail("lens_output.patch_diff", "must be empty for VERDICT_ONLY lenses")
    return output


def _validate_handle(
    handle: Any, field: str, *, task_dir: Path | None, required: bool
) -> dict | None:
    if handle is None:
        if required:
            _fail(field, "must not be null")
        return None
    if not isinstance(handle, dict):
        _fail(field, "must be an object")
    _check_keys(handle, field, required=("path", "sha256"))
    validate_repo_path(handle["path"], f"{field}.path")
    validate_sha256(handle["sha256"], f"{field}.sha256")
    if task_dir is not None:
        base = task_dir.resolve()
        target = (base / handle["path"]).resolve()
        if target == base or not target.is_relative_to(base):
            _fail(f"{field}.path", "escapes the task directory")
        if not target.is_file():
            _fail(f"{field}.path", "referenced file does not exist")
        if sha256_hex(target.read_bytes()) != handle["sha256"]:
            _fail(f"{field}.sha256", "does not match the referenced file")
    return handle


def validate_review_bundle(
    bundle: Any,
    *,
    task_dir: str | os.PathLike | None = None,
    expected_task_id: str | None = None,
    expected_round: int | None = None,
) -> dict:
    if not isinstance(bundle, dict):
        _fail("review_bundle", "must be an object")
    _check_keys(
        bundle,
        "review_bundle",
        required=(
            "schema_version",
            "task_id",
            "round",
            "artifact_id",
            "commit_sha",
            "snapshot_sha256",
            "producer_session_id",
            "status",
            "lenses",
            "defects",
            "applied_patches",
            "created_at",
        ),
    )
    if bundle["schema_version"] != REVIEW_BUNDLE_SCHEMA_VERSION:
        _fail(
            "review_bundle.schema_version",
            f"must be {REVIEW_BUNDLE_SCHEMA_VERSION!r}",
        )
    validate_id(bundle["task_id"], "review_bundle.task_id")
    if not _is_int(bundle["round"]) or bundle["round"] < 1:
        _fail("review_bundle.round", "must be an integer >= 1")
    tdir = Path(task_dir) if task_dir is not None else None
    if tdir is not None and bundle["task_id"] != tdir.name:
        _fail(
            "review_bundle.task_id",
            f"must match the task directory name {tdir.name!r}",
        )
    if expected_task_id is not None and bundle["task_id"] != expected_task_id:
        _fail(
            "review_bundle.task_id",
            f"must match expected task_id {expected_task_id!r}",
        )
    if expected_round is not None:
        if not _is_int(expected_round) or expected_round < 1:
            _fail("expected_round", "must be an integer >= 1")
        if bundle["round"] != expected_round:
            _fail(
                "review_bundle.round",
                f"must match expected round {expected_round}",
            )
    validate_id(bundle["artifact_id"], "review_bundle.artifact_id")
    validate_git_sha(bundle["commit_sha"], "review_bundle.commit_sha")
    validate_sha256(bundle["snapshot_sha256"], "review_bundle.snapshot_sha256")
    _nonempty_str(
        bundle["producer_session_id"], "review_bundle.producer_session_id", 200
    )
    if bundle["status"] not in ("PASS", "BLOCK", "UNDECIDABLE"):
        _fail("review_bundle.status", "must be PASS, BLOCK or UNDECIDABLE")
    lenses = bundle["lenses"]
    if not isinstance(lenses, list) or len(lenses) < 1 or len(lenses) > 32:
        _fail("review_bundle.lenses", "must be an array of 1..32 lens entries")
    seen_ids: set[str] = set()
    has_exit1 = False
    has_exit2 = False
    for idx, entry in enumerate(lenses):
        field = f"review_bundle.lenses[{idx}]"
        if not isinstance(entry, dict):
            _fail(field, "must be an object")
        _check_keys(
            entry,
            field,
            required=(
                "role_id",
                "mode",
                "exit_code",
                "session_id",
                "output",
                "patch",
            ),
        )
        role_id = _safe_identifier(entry["role_id"], f"{field}.role_id", 200)
        if role_id in seen_ids:
            _fail("review_bundle.lenses", "role_id values must be unique")
        seen_ids.add(role_id)
        mode = entry["mode"]
        if mode not in LENS_MODES:
            _fail(f"{field}.mode", "must be VERDICT_ONLY or DIRECT_PATCH")
        exit_code = entry["exit_code"]
        if not _is_int(exit_code) or exit_code not in (0, 1, 2):
            _fail(f"{field}.exit_code", "must be 0, 1 or 2")
        if exit_code == 2:
            has_exit2 = True
        elif exit_code == 1:
            has_exit1 = True
        _nonempty_str(entry["session_id"], f"{field}.session_id", 200)
        if entry["session_id"] == bundle["producer_session_id"]:
            _fail(
                f"{field}.session_id",
                "self-review forbidden: lens session_id must differ from producer_session_id",
            )
        _validate_handle(entry["output"], f"{field}.output", task_dir=tdir, required=True)
        patch = _validate_handle(
            entry["patch"], f"{field}.patch", task_dir=tdir, required=False
        )
        if mode == VERDICT_ONLY and patch is not None:
            _fail(f"{field}.patch", "must be null for VERDICT_ONLY lenses")
    expected_exit = 2 if has_exit2 else (1 if has_exit1 else 0)
    expected_status = EXIT_RESULT_MAP[expected_exit]
    if bundle["status"] != expected_status:
        _fail(
            "review_bundle.status",
            f"must be {expected_status!r} for the lens exit codes",
        )
    defects = bundle["defects"]
    if not isinstance(defects, list) or len(defects) > 5000:
        _fail("review_bundle.defects", "must be an array of at most 5000 defects")
    for idx, defect in enumerate(defects):
        validate_defect(defect)
    applied = bundle["applied_patches"]
    if not isinstance(applied, list) or len(applied) > 128:
        _fail(
            "review_bundle.applied_patches",
            "must be an array of at most 128 paths",
        )
    seen_patch_paths: set[str] = set()
    for idx, path in enumerate(applied):
        validate_repo_path(path, f"review_bundle.applied_patches[{idx}]")
        if path in seen_patch_paths:
            _fail("review_bundle.applied_patches", "items must be unique")
        seen_patch_paths.add(path)
    validate_timestamp(bundle["created_at"], "review_bundle.created_at")
    return bundle


def review_bundle_path(task_dir: str | os.PathLike, round_num: int) -> Path:
    return Path(task_dir) / "reviews" / f"round-{round_num:03d}" / "bundle.json"


def load_review_bundle(
    task_dir: str | os.PathLike,
    round_num: int,
    *,
    verify_files: bool = True,
    bundle_path: str | os.PathLike | None = None,
) -> dict:
    path = (
        Path(bundle_path)
        if bundle_path is not None
        else review_bundle_path(task_dir, round_num)
    )
    if not path.is_file():
        raise BoardError(f"review bundle not found: {path}")
    try:
        bundle = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise BoardError(f"review bundle is not valid JSON: {exc}") from exc
    try:
        validate_review_bundle(
            bundle,
            task_dir=task_dir if verify_files else None,
            expected_task_id=Path(task_dir).name,
            expected_round=round_num,
        )
    except ValidationError as exc:
        from .errors import IntegrityError

        raise IntegrityError(f"invalid review bundle: {exc}") from exc
    return copy.deepcopy(bundle)


# ---------------------------------------------------------------------- patch utilities


def _unquote_git_path(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        try:
            parsed = ast.literal_eval(text)
            if isinstance(parsed, str):
                return parsed
        except Exception as exc:
            raise ValidationError(f"invalid quoted git path: {value}") from exc
    return text


def _strip_ab_prefix(value: str, prefix: str) -> str:
    if value.startswith(prefix):
        return value[len(prefix) :]
    return value


def _validate_patch_path(path: str, field: str) -> str:
    validate_repo_path(path, field)
    for component in path.split("/"):
        if component.casefold() in FORBIDDEN_PATCH_COMPONENTS:
            _fail(field, f"forbidden path component: {component}")
    return path


def _parse_diff_git_header(line: str) -> tuple[str | None, str | None]:
    remainder = line[len("diff --git ") :]
    if not remainder:
        return None, None
    tokens: list[str] = []
    i = 0
    while i < len(remainder) and len(tokens) < 2:
        while i < len(remainder) and remainder[i] == " ":
            i += 1
        if i >= len(remainder):
            break
        if remainder[i] == '"':
            start = i
            i += 1
            escaped = False
            while i < len(remainder):
                ch = remainder[i]
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    i += 1
                    break
                i += 1
            tokens.append(remainder[start:i])
        else:
            start = i
            if remainder.startswith("a/", i):
                marker = remainder.find(" b/", i + 2)
                if marker != -1:
                    tokens.append(remainder[start:marker])
                    i = marker + 1
                    continue
            while i < len(remainder) and remainder[i] != " ":
                i += 1
            tokens.append(remainder[start:i])
    if len(tokens) != 2:
        return None, None
    old = _unquote_git_path(tokens[0])
    new = _unquote_git_path(tokens[1])
    return _strip_ab_prefix(old, "a/"), _strip_ab_prefix(new, "b/")


def _decode_utf8_path(data: bytes, field: str = "git apply --numstat path") -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PatchApplyError(
            f"{field} is not valid UTF-8: {exc}", stage="validate"
        ) from exc


def _parse_numstat_z(data: bytes) -> list[str]:
    tokens = data.split(b"\0")
    if tokens and tokens[-1] == b"":
        tokens = tokens[:-1]
    paths: list[str] = []
    i = 0
    while i < len(tokens):
        token = _decode_utf8_path(tokens[i])
        i += 1
        if token == "":
            continue
        parts = token.split("\t", 2)
        if len(parts) != 3:
            raise ValidationError("cannot parse git apply --numstat output")
        added, deleted, path = parts
        if added == "-" or deleted == "-":
            raise ValidationError("binary patches are not allowed")
        if path == "":
            if i + 1 >= len(tokens):
                raise ValidationError("truncated rename record in numstat output")
            old_path = _decode_utf8_path(tokens[i])
            new_path = _decode_utf8_path(tokens[i + 1])
            i += 2
            paths.extend([old_path, new_path])
        else:
            paths.append(path)
    return paths


def derive_patch_paths(patch_diff: Any) -> list[str]:
    """Derive and validate every old/new repository path touched by a patch."""
    if not isinstance(patch_diff, str):
        raise ValidationError("patch_diff must be a string")
    if patch_diff.strip() == "":
        raise ValidationError("patch_diff is empty")
    if "\x00" in patch_diff:
        raise ValidationError("patch_diff must not contain NUL")
    for line in patch_diff.splitlines():
        if "GIT binary patch" in line or "Binary files " in line:
            raise ValidationError("binary patches are not allowed")
        stripped = line.strip()
        if re.match(
            r"^(?:new file mode|deleted file mode|old mode|new mode)\s+(?:120000|160000)(?:\s|$)",
            stripped,
        ):
            raise ValidationError("symlink and submodule patches are not allowed")
        if re.match(
            r"^index\s+\S+\s+(?:120000|160000)(?:\s|$)", stripped
        ):
            raise ValidationError("symlink and submodule patches are not allowed")

    try:
        patch_bytes = patch_diff.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise PatchApplyError(
            f"patch_diff is not valid UTF-8: {exc}", stage="validate"
        ) from exc
    proc = subprocess.run(
        ["git", "apply", "--numstat", "-z"],
        input=patch_bytes,
        capture_output=True,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ValidationError(f"patch is not a valid git diff: {detail}")
    numstat_paths = _parse_numstat_z(proc.stdout)

    header_paths: list[str] = []
    current: dict | None = None
    sections: list[dict] = []

    def finish_section() -> None:
        nonlocal current
        if current is not None:
            sections.append(current)
            current = None

    for line in patch_diff.splitlines():
        if line.startswith("diff --git "):
            finish_section()
            old_h, new_h = _parse_diff_git_header(line)
            current = {
                "header_old": old_h,
                "header_new": new_h,
                "minus": None,
                "plus": None,
                "rename_from": None,
                "rename_to": None,
                "new_file": False,
                "deleted_file": False,
            }
        elif current is None:
            continue
        elif line.startswith("--- "):
            value = _unquote_git_path(line[4:].split("\t", 1)[0])
            if value != "/dev/null":
                current["minus"] = _strip_ab_prefix(value, "a/")
        elif line.startswith("+++ "):
            value = _unquote_git_path(line[4:].split("\t", 1)[0])
            if value != "/dev/null":
                current["plus"] = _strip_ab_prefix(value, "b/")
        elif line.startswith("rename from "):
            current["rename_from"] = _unquote_git_path(line[len("rename from ") :])
        elif line.startswith("rename to "):
            current["rename_to"] = _unquote_git_path(line[len("rename to ") :])
        elif line.startswith("new file mode "):
            current["new_file"] = True
        elif line.startswith("deleted file mode "):
            current["deleted_file"] = True
    finish_section()

    for section in sections:
        old_path = section["rename_from"]
        new_path = section["rename_to"]
        if old_path is None and not section["new_file"]:
            old_path = section["minus"]
            if old_path is None:
                old_path = section["header_old"]
        if new_path is None and not section["deleted_file"]:
            new_path = section["plus"]
            if new_path is None:
                new_path = section["header_new"]
        for candidate in (old_path, new_path):
            if candidate:
                header_paths.append(candidate)

    ordered: list[str] = []
    seen: set[str] = set()
    for path in [*header_paths, *numstat_paths]:
        if path is None or path == "":
            continue
        if path not in seen:
            seen.add(path)
            ordered.append(path)
    if not ordered:
        raise ValidationError("patch does not contain any file changes")
    for idx, path in enumerate(ordered):
        _validate_patch_path(path, f"patch.paths[{idx}]")
    return ordered


def validate_patch(
    patch_diff: Any,
    *,
    allowed_patch_globs: list[str],
    frozen_globs: list[str],
) -> dict:
    for idx, pattern in enumerate(allowed_patch_globs):
        validate_glob_pattern(pattern, f"allowed_patch_globs[{idx}]")
    for idx, pattern in enumerate(frozen_globs):
        validate_glob_pattern(pattern, f"frozen_globs[{idx}]")
    try:
        paths = derive_patch_paths(patch_diff)
    except ValidationError as exc:
        return {"paths": [], "errors": [str(exc)]}
    errors: list[str] = []
    for path in paths:
        if not any(glob_match(pattern, path) for pattern in allowed_patch_globs):
            errors.append(f"path not allowed by allowed_patch_globs: {path}")
        for pattern in frozen_globs:
            if glob_match(pattern, path):
                errors.append(f"path matches frozen boundary {pattern}: {path}")
                break
    return {"paths": paths, "errors": errors}


def _git_env() -> dict:
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "agent-blackboard",
            "GIT_AUTHOR_EMAIL": "agent-blackboard@example.invalid",
            "GIT_COMMITTER_NAME": "agent-blackboard",
            "GIT_COMMITTER_EMAIL": "agent-blackboard@example.invalid",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    return env


def _run_git(
    cwd: Path | str, args: list[str], input_bytes: bytes | None = None
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        input=input_bytes,
        capture_output=True,
        env=_git_env(),
    )


def _remove_worktree(repo_path: Path, worktree_path: Path) -> None:
    _run_git(repo_path, ["worktree", "remove", "--force", str(worktree_path)])
    if worktree_path.exists():
        shutil.rmtree(worktree_path, ignore_errors=True)
    _run_git(repo_path, ["worktree", "prune"])


def _branch_active_elsewhere(repo_path: Path, branch: str) -> bool:
    proc = _run_git(repo_path, ["worktree", "list", "--porcelain"])
    if proc.returncode != 0:
        return True
    target = f"branch refs/heads/{branch}"
    for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
        if line.strip() == target:
            return True
    return False


def _delete_branch_if_safe(repo_path: Path, branch: str) -> bool:
    if _branch_active_elsewhere(repo_path, branch):
        return False
    proc = _run_git(repo_path, ["branch", "-D", branch])
    return proc.returncode == 0


def _validate_branch_name(branch: Any) -> str:
    if not isinstance(branch, str) or branch == "" or branch.strip() == "":
        raise ValidationError("branch must be a non-empty string")
    if len(branch) > 200:
        raise ValidationError("branch must be at most 200 characters")
    if branch.startswith("-") or branch.startswith("/") or branch.endswith("/"):
        raise ValidationError("branch is not a valid git branch name")
    if ".." in branch or "@{" in branch or "//" in branch or branch.endswith("."):
        raise ValidationError("branch is not a valid git branch name")
    for ch in branch:
        if (
            ch.isspace()
            or ord(ch) < 32
            or ord(ch) == 0x7F
            or ch in "~^:?*[\\"
        ):
            raise ValidationError("branch contains invalid characters")
    for component in branch.split("/"):
        if (
            component == ""
            or component.startswith(".")
            or component.endswith(".")
            or component.endswith(".lock")
        ):
            raise ValidationError("branch is not a valid git branch name")
    return branch


def _worktree_for_branch(repo_path: Path, branch: str) -> Path | None:
    proc = _run_git(repo_path, ["worktree", "list", "--porcelain"])
    if proc.returncode != 0:
        raise PatchMergeError("cannot list git worktrees")
    current: Path | None = None
    for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
        if line.startswith("worktree "):
            current = Path(line[len("worktree "):])
        elif line.strip() == f"branch refs/heads/{branch}":
            return current
    return None


def merge_patch_back(
    repo_root: str | os.PathLike,
    branch: str,
    *,
    target_branch: str,
    commit_sha: str | None = None,
) -> dict:
    """Explicitly merge a completed patch branch into a clean target branch (ff-only).

    Never resets or discards the target working tree. All preconditions
    (clean target worktree, fast-forward ancestry, matching commit) are checked
    before the merge; a failed check leaves the repository unchanged.
    """
    branch = _validate_branch_name(branch)
    target_branch = _validate_branch_name(target_branch)
    if commit_sha is not None:
        validate_git_sha(commit_sha, "commit_sha")
    repo_path = Path(repo_root)
    if not repo_path.is_dir():
        raise PatchMergeError("repo_root does not exist", stage="validate")
    if branch == target_branch:
        raise PatchMergeError("source and target branches must differ", stage="validate")
    source_ref = f"refs/heads/{branch}"
    target_ref = f"refs/heads/{target_branch}"
    source_tip = _run_git(repo_path, ["rev-parse", "--verify", f"{source_ref}^{{commit}}"])
    if source_tip.returncode != 0:
        raise PatchMergeError(f"source branch not found: {branch}", stage="validate")
    target_tip = _run_git(repo_path, ["rev-parse", "--verify", f"{target_ref}^{{commit}}"])
    if target_tip.returncode != 0:
        raise PatchMergeError(f"target branch not found: {target_branch}", stage="validate")
    source_sha = source_tip.stdout.decode("utf-8", errors="replace").strip()
    target_sha = target_tip.stdout.decode("utf-8", errors="replace").strip()
    if commit_sha is not None and source_sha != commit_sha:
        raise PatchMergeError(
            "source branch tip does not match the final commit_sha", stage="validate"
        )
    worktree = _worktree_for_branch(repo_path, target_branch)
    if worktree is None:
        raise PatchMergeError(
            f"target branch {target_branch!r} is not checked out in a worktree",
            stage="validate",
        )
    if not worktree.is_dir():
        raise PatchMergeError("target worktree does not exist", stage="validate")
    current_branch = _run_git(worktree, ["symbolic-ref", "--quiet", "--short", "HEAD"])
    if (
        current_branch.returncode != 0
        or current_branch.stdout.decode("utf-8", errors="replace").strip()
        != target_branch
    ):
        raise PatchMergeError(
            f"target worktree is not on branch {target_branch!r}", stage="validate"
        )
    dirty = _run_git(
        worktree, ["status", "--porcelain", "--untracked-files=normal"]
    )
    if dirty.returncode != 0:
        raise PatchMergeError("cannot inspect target worktree status", stage="validate")
    if dirty.stdout.strip():
        raise PatchMergeError(
            "target worktree is dirty; refusing merge-back", stage="validate"
        )
    if source_sha == target_sha:
        return {
            "branch": branch,
            "target_branch": target_branch,
            "merged_commit": source_sha,
            "already_merged": True,
        }
    ancestor = _run_git(
        repo_path, ["merge-base", "--is-ancestor", target_sha, source_sha]
    )
    if ancestor.returncode == 1:
        raise PatchMergeError(
            "merge-back is not a fast-forward; rebase or merge manually",
            stage="validate",
        )
    if ancestor.returncode != 0:
        raise PatchMergeError("cannot verify fast-forward ancestry", stage="validate")
    merged = _run_git(worktree, ["merge", "--ff-only", "--no-edit", source_sha])
    if merged.returncode != 0:
        raise PatchMergeError(
            "git merge --ff-only failed: "
            + merged.stderr.decode("utf-8", errors="replace").strip(),
            stage="merge",
        )
    head = _run_git(worktree, ["rev-parse", "HEAD"])
    if head.returncode != 0 or head.stdout.decode("utf-8", errors="replace").strip() != source_sha:
        raise PatchMergeError(
            "post-merge HEAD does not match the source commit", stage="merge"
        )
    return {
        "branch": branch,
        "target_branch": target_branch,
        "merged_commit": source_sha,
        "already_merged": False,
    }


def gc_patch_branches(
    repo_root: str | os.PathLike,
    *,
    target_branch: str,
    prefix: str = "collab-patch-",
    dry_run: bool = False,
) -> dict:
    """Delete patch branches that are fully merged into target_branch.

    Unmerged branches and branches checked out in any worktree are kept.
    """
    target_branch = _validate_branch_name(target_branch)
    if not isinstance(prefix, str) or not prefix or any(
        ch.isspace() or ch in "~^:?*[\\" for ch in prefix
    ):
        raise PatchMergeError("prefix is invalid", stage="gc")
    repo_path = Path(repo_root)
    if not repo_path.is_dir():
        raise PatchMergeError("repo_root does not exist", stage="gc")
    target_ref = f"refs/heads/{target_branch}"
    if (
        _run_git(repo_path, ["rev-parse", "--verify", f"{target_ref}^{{commit}}"]).returncode
        != 0
    ):
        raise PatchMergeError(f"target branch not found: {target_branch}", stage="gc")
    merged_proc = _run_git(repo_path, ["branch", "--merged", target_branch])
    if merged_proc.returncode != 0:
        raise PatchMergeError("cannot list merged branches", stage="gc")
    merged_names = set()
    for line in merged_proc.stdout.decode("utf-8", errors="replace").splitlines():
        name = line.strip().lstrip("* ").strip()
        if name:
            merged_names.add(name)
    refs = _run_git(
        repo_path,
        [
            "for-each-ref",
            "--format=%(refname:short)",
            f"refs/heads/{prefix}*",
        ],
    )
    if refs.returncode != 0:
        raise PatchMergeError("cannot list patch branches", stage="gc")
    deleted: list[str] = []
    kept: list[dict] = []
    candidates = [
        line.strip()
        for line in refs.stdout.decode("utf-8", errors="replace").splitlines()
        if line.strip()
    ]
    for branch in candidates:
        if branch not in merged_names:
            kept.append({"branch": branch, "reason": "not merged into target"})
            continue
        if _branch_active_elsewhere(repo_path, branch):
            kept.append({"branch": branch, "reason": "checked out in a worktree"})
            continue
        if dry_run:
            kept.append({"branch": branch, "reason": "would delete"})
            continue
        proc = _run_git(repo_path, ["branch", "-d", branch])
        if proc.returncode != 0:
            kept.append(
                {
                    "branch": branch,
                    "reason": "git branch -d failed: "
                    + proc.stderr.decode("utf-8", errors="replace").strip(),
                }
            )
            continue
        deleted.append(branch)
    return {
        "target_branch": target_branch,
        "prefix": prefix,
        "dry_run": dry_run,
        "deleted": deleted,
        "kept": kept,
    }


def apply_patch_sequence(
    repo_root: str | os.PathLike,
    base_commit: str,
    patches: list[str],
    *,
    branch: str,
    worktree_path: str | os.PathLike,
    actor: str | None = None,
    diff_base_commit: str | None = None,
) -> dict:
    validate_git_sha(base_commit, "base_commit")
    if diff_base_commit is not None:
        validate_git_sha(diff_base_commit, "diff_base_commit")
    branch = _validate_branch_name(branch)
    if not isinstance(patches, list) or not patches:
        raise PatchApplyError("patches must be a non-empty list", stage="validate")
    for idx, patch in enumerate(patches):
        if not isinstance(patch, str) or patch.strip() == "":
            raise PatchApplyError(
                "patch must be a non-empty string",
                stage="validate",
                patch_index=idx,
            )
    repo_path = Path(repo_root)
    if not repo_path.is_dir():
        raise PatchApplyError("repo_root does not exist", stage="setup")
    worktree = Path(worktree_path)
    message = "collab: apply lens patches"
    if actor:
        message += f" by {actor}"
    succeeded = False
    try:
        worktree.parent.mkdir(parents=True, exist_ok=True)
        _remove_worktree(repo_path, worktree)
        _delete_branch_if_safe(repo_path, branch)
        add = _run_git(
            repo_path, ["worktree", "add", "--detach", str(worktree), base_commit]
        )
        if add.returncode != 0:
            raise PatchApplyError(
                "git worktree add failed: "
                + add.stderr.decode("utf-8", errors="replace").strip(),
                stage="setup",
                returncode=add.returncode,
                stderr=add.stderr.decode("utf-8", errors="replace"),
            )
        checkout = _run_git(worktree, ["checkout", "-B", branch])
        if checkout.returncode != 0:
            raise PatchApplyError(
                "git checkout -B failed: "
                + checkout.stderr.decode("utf-8", errors="replace").strip(),
                stage="setup",
                returncode=checkout.returncode,
                stderr=checkout.stderr.decode("utf-8", errors="replace"),
            )
        for idx, patch in enumerate(patches):
            try:
                data = patch.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise PatchApplyError(
                    f"patch {idx} is not valid UTF-8: {exc}",
                    stage="validate",
                    patch_index=idx,
                ) from exc
            check = _run_git(worktree, ["apply", "--check", "-"], input_bytes=data)
            if check.returncode != 0:
                stderr = check.stderr.decode("utf-8", errors="replace")
                raise PatchApplyError(
                    f"patch {idx} failed git apply --check: {stderr.strip()}",
                    stage="check",
                    patch_index=idx,
                    returncode=check.returncode,
                    stderr=stderr,
                )
            applied = _run_git(worktree, ["apply", "-"], input_bytes=data)
            if applied.returncode != 0:
                stderr = applied.stderr.decode("utf-8", errors="replace")
                raise PatchApplyError(
                    f"patch {idx} failed git apply: {stderr.strip()}",
                    stage="apply",
                    patch_index=idx,
                    returncode=applied.returncode,
                    stderr=stderr,
                )
        staged = _run_git(worktree, ["add", "-A"])
        if staged.returncode != 0:
            raise PatchApplyError(
                "git add failed: "
                + staged.stderr.decode("utf-8", errors="replace").strip(),
                stage="stage",
                returncode=staged.returncode,
                stderr=staged.stderr.decode("utf-8", errors="replace"),
            )
        commit = _run_git(
            worktree,
            [*COMMIT_CONFIG_ARGS, "commit", "--no-verify", "-m", message],
        )
        if commit.returncode != 0:
            raise PatchApplyError(
                "git commit failed: "
                + commit.stderr.decode("utf-8", errors="replace").strip(),
                stage="commit",
                returncode=commit.returncode,
                stderr=commit.stderr.decode("utf-8", errors="replace"),
            )
        head = _run_git(worktree, ["rev-parse", "HEAD"])
        if head.returncode != 0:
            raise PatchApplyError(
                "git rev-parse HEAD failed: "
                + head.stderr.decode("utf-8", errors="replace").strip(),
                stage="commit",
            )
        try:
            commit_sha = head.stdout.decode("utf-8").strip()
        except UnicodeDecodeError as exc:
            raise PatchApplyError(
                f"git rev-parse HEAD output is not valid UTF-8: {exc}",
                stage="commit",
            ) from exc
        if commit_sha == base_commit:
            raise PatchApplyError(
                "patch sequence produced no new commit", stage="commit"
            )
        compare_base = diff_base_commit or base_commit
        diff = _run_git(
            worktree,
            [
                "-c",
                "core.quotepath=false",
                "diff",
                "--name-status",
                "-z",
                "--find-renames",
                compare_base,
                commit_sha,
            ],
        )
        if diff.returncode != 0:
            raise PatchApplyError(
                "git diff failed: "
                + diff.stderr.decode("utf-8", errors="replace").strip(),
                stage="diff",
                returncode=diff.returncode,
                stderr=diff.stderr.decode("utf-8", errors="replace"),
            )
        try:
            changes = parse_name_status_z(diff.stdout)
        except ValueError as exc:
            raise PatchApplyError(
                f"cannot parse git diff output: {exc}", stage="diff"
            ) from exc
        changed_files: list[dict] = []
        for path, change_type, old_path in changes:
            entry: dict[str, Any] = {"path": path, "change_type": change_type}
            if change_type == "renamed":
                entry["old_path"] = old_path
            changed_files.append(entry)
        succeeded = True
        return {
            "commit_sha": commit_sha,
            "changed_files": changed_files,
            "branch": branch,
        }
    except PatchApplyError:
        raise
    except Exception as exc:
        raise PatchApplyError(f"patch sequence failed: {exc}", stage="unexpected") from exc
    finally:
        _remove_worktree(repo_path, worktree)
        if not succeeded:
            _delete_branch_if_safe(repo_path, branch)


def patch_ident(
    board_root: str | os.PathLike,
    repo_root: str | os.PathLike,
    task_id: str,
) -> str:
    source = f"{Path(board_root).resolve()}|{Path(repo_root).resolve()}|{task_id}"
    return sha256_hex(source)[:16]


def patch_worktree_path(ident: str, round_num: int) -> Path:
    return (
        Path(tempfile.gettempdir())
        / "agent-blackboard-collab"
        / ident
        / f"r{round_num:03d}"
    )


def patch_branch(ident: str, round_num: int) -> str:
    return f"collab-patch-{ident}-r{round_num:03d}"


def revised_artifact_id(ident: str, round_num: int) -> str:
    return f"art-{ident[:12]}-r{round_num:03d}-patch"


# ---------------------------------------------------------------------- LensRunner


def _force_rmtree(path: Path | None) -> None:
    if path is None:
        return
    try:
        for item in sorted(path.rglob("*"), reverse=True):
            try:
                os.chmod(item, 0o700 if item.is_dir() else 0o600)
            except OSError:
                pass
    except OSError:
        pass
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    shutil.rmtree(path, ignore_errors=True)


class LensRunner:
    """Run configured lenses in parallel isolated sandboxes and build a bundle."""

    def __init__(
        self,
        board: Any,
        adapter: Any,
        max_workers: int = 4,
        clock: Any = None,
    ) -> None:
        if not _is_int(max_workers) or max_workers < 1:
            raise ValidationError("max_workers must be an integer >= 1")
        self.board = board
        self.adapter = adapter
        self.max_workers = max_workers
        self.clock = clock

    def _now(self) -> str:
        if self.clock is None:
            return self.board.now()
        value = self.clock() if callable(self.clock) else self.clock
        return validate_timestamp(value, "clock")

    @staticmethod
    def _archive(repo_root: str, commit_sha: str) -> bytes:
        proc = subprocess.run(
            ["git", "-C", repo_root, "archive", "--format=tar", commit_sha],
            capture_output=True,
            env=_git_env(),
        )
        if proc.returncode != 0:
            raise RuntimeError(
                "git archive failed: "
                + proc.stderr.decode("utf-8", errors="replace").strip()
            )
        return proc.stdout

    @staticmethod
    def _diff(repo_root: str, base_commit: str, commit_sha: str) -> bytes:
        proc = subprocess.run(
            [
                "git",
                "-C",
                repo_root,
                "-c",
                "core.quotepath=false",
                "diff",
                "--no-color",
                base_commit,
                commit_sha,
            ],
            capture_output=True,
            env=_git_env(),
        )
        if proc.returncode != 0:
            raise RuntimeError(
                "git diff failed: "
                + proc.stderr.decode("utf-8", errors="replace").strip()
            )
        return proc.stdout

    def _relative_to_task(self, task_dir: Path, path: Path, field: str) -> str:
        base = task_dir.resolve()
        target = path.resolve()
        if target == base or not target.is_relative_to(base):
            raise ValidationError(f"{field}: path escapes the task directory")
        return target.relative_to(base).as_posix()

    def run(
        self,
        task_id: str,
        state: dict,
        spec: dict,
        artifact: dict,
        lenses: list[dict],
        *,
        producer_session_id: str | None = None,
        round_dir: str | os.PathLike | None = None,
    ) -> dict:
        validate_id(task_id, "task_id")
        if not isinstance(state, dict) or state.get("state") != "VERIFYING":
            raise InvalidTransition("LensRunner requires a VERIFYING task state")
        round_num = state.get("round")
        if not _is_int(round_num) or round_num < 1:
            raise ValidationError("state.round must be an integer >= 1")
        attempt_id = state.get("active_attempt_id")
        if not isinstance(attempt_id, str) or attempt_id == "":
            raise ValidationError("state.active_attempt_id is required")
        validate_spec(spec)
        validate_artifact(artifact)
        if artifact["task_id"] != task_id:
            raise ValidationError("artifact.task_id must match task_id")
        if artifact["round"] != round_num:
            raise ValidationError("artifact.round must match state.round")
        if not isinstance(lenses, list) or len(lenses) < 1 or len(lenses) > 32:
            raise ValidationError("lenses must be an array of 1..32 lenses")
        validated_lenses = [copy.deepcopy(validate_role_lens(item)) for item in lenses]
        lens_ids = [lens["id"] for lens in validated_lenses]
        if len(set(lens_ids)) != len(lens_ids):
            raise ValidationError("lens ids must be unique")

        workspace = artifact["workspace"]
        repo_root = str(workspace["repo_root"])
        base_commit = workspace["base_commit"]
        commit_sha = workspace["commit_sha"]
        archive_bytes = self._archive(repo_root, commit_sha)
        snapshot_sha256 = sha256_hex(archive_bytes)
        diff_bytes = self._diff(repo_root, base_commit, commit_sha)

        task_dir = Path(self.board.task_dir(task_id))
        if round_dir is not None:
            raw_round_dir = Path(round_dir)
            if raw_round_dir.is_absolute():
                reviews_dir = raw_round_dir
            else:
                reviews_dir = task_dir / raw_round_dir
        else:
            reviews_dir = task_dir / "reviews" / f"round-{round_num:03d}"
        patches_dir = task_dir / "patches" / f"round-{round_num:03d}"
        self._relative_to_task(task_dir, reviews_dir, "round_dir")
        self._relative_to_task(task_dir, patches_dir, "patches_dir")
        reviews_dir.mkdir(parents=True, exist_ok=True)
        patches_dir.mkdir(parents=True, exist_ok=True)

        if producer_session_id is None:
            producer_session_id = "lens-bundle-" + sha256_hex(
                f"{task_id}|{round_num}|{artifact['artifact_id']}|{commit_sha}|{snapshot_sha256}"
            )[:16]
        _nonempty_str(producer_session_id, "producer_session_id", 200)

        spec_bytes = canonical_bytes(spec)
        artifact_payload = {
            key: value for key, value in artifact.items() if key != "summary"
        }

        def synthetic(role_id: str, rule_id: str, message: str) -> dict:
            summary = _compact(message, 1000)
            session_id = f"lens-{role_id}"[:200]
            if session_id == producer_session_id:
                digest = sha256_hex(f"{role_id}|{producer_session_id}")[:16]
                session_id = f"lens-{role_id}-synthetic-{digest}"[:200]
                if session_id == producer_session_id:
                    session_id = "lens-synthetic-" + digest
            return {
                "role_id": role_id,
                "exit_code": 2,
                "defects": [
                    {
                        "file": "spec.json",
                        "line": 1,
                        "rule_id": rule_id,
                        "summary": summary,
                        "repro_cmd": "",
                    }
                ],
                "patch_diff": "",
                "session_id": session_id,
            }

        def persist(role_id: str, output: dict) -> None:
            out_path = reviews_dir / f"{role_id}.json"
            patch_path = patches_dir / f"{role_id}.patch"
            patch_diff = output["patch_diff"]
            if patch_diff:
                atomic_write_bytes(patch_path, patch_diff.encode("utf-8"))
            elif patch_path.exists():
                try:
                    patch_path.unlink()
                except OSError:
                    pass
            atomic_write_bytes(out_path, canonical_bytes(output))

        def build_lens_payload(lens: dict) -> dict:
            return {
                "role_id": lens["id"],
                "bot": lens["bot"],
                "mode": lens["mode"],
                "scope_globs": list(lens["scope_globs"]),
                "allowed_patch_globs": list(lens["allowed_patch_globs"]),
                "rubric_path": lens.get("rubric_path"),
            }

        def self_review_guard(role_id: str, lens: dict, candidate: dict) -> dict:
            if candidate["session_id"] == producer_session_id:
                return synthetic(
                    role_id,
                    "lens-self-review",
                    "self-review forbidden: lens session_id equals producer_session_id",
                )
            if lens["bot"] == artifact["producer"]:
                return synthetic(
                    role_id,
                    "lens-self-review",
                    "self-review forbidden: lens bot equals artifact producer",
                )
            return candidate

        def run_lens(lens: dict) -> dict:
            role_id = lens["id"]
            out_path = reviews_dir / f"{role_id}.json"
            if out_path.is_file():
                try:
                    existing = json.loads(out_path.read_text(encoding="utf-8"))
                    validate_lens_output(existing, lens=lens)
                    output = self_review_guard(role_id, lens, copy.deepcopy(existing))
                except Exception as exc:
                    output = synthetic(
                        role_id,
                        "lens-invalid-output",
                        f"existing lens output is invalid: {exc}",
                    )
                persist(role_id, output)
                return output

            sandbox: Path | None = None
            try:
                sandbox = Path(
                    tempfile.mkdtemp(
                        prefix=f"agent-blackboard-lens-{_safe_name(role_id)}-"
                    )
                )
                with tarfile.open(
                    fileobj=io.BytesIO(archive_bytes), mode="r:"
                ) as tar:
                    try:
                        tar.extractall(path=str(sandbox), filter="data")
                    except TypeError:  # pragma: no cover - older Python
                        tar.extractall(path=str(sandbox))
                spec_path = sandbox / "spec.json"
                diff_path = sandbox / "diff.patch"
                lens_path = sandbox / "lens.json"
                spec_path.write_bytes(spec_bytes)
                diff_path.write_bytes(diff_bytes)
                lens_path.write_bytes(
                    canonical_bytes(build_lens_payload(lens))
                )
                if lens["mode"] == VERDICT_ONLY:
                    for path in (spec_path, diff_path, lens_path):
                        try:
                            os.chmod(path, 0o444)
                        except OSError:
                            pass
                lens_state = copy.deepcopy(state)
                lens_state["lens"] = build_lens_payload(lens)
                lens_state["producer_session_id"] = producer_session_id
                raw = self.adapter.spawn_subagent(
                    "lens",
                    task=task_id,
                    state=copy.deepcopy(lens_state),
                    attempt_id=attempt_id,
                    sandbox_dir=str(sandbox),
                    spec=copy.deepcopy(spec),
                    artifact=copy.deepcopy(artifact_payload),
                )
            except Exception as exc:
                output = synthetic(role_id, "lens-error", str(exc))
                persist(role_id, output)
                return output
            finally:
                _force_rmtree(sandbox)
            try:
                validate_lens_output(raw, lens=lens)
                output = self_review_guard(role_id, lens, copy.deepcopy(raw))
            except Exception as exc:
                output = synthetic(
                    role_id,
                    "lens-invalid-output",
                    f"lens returned invalid output: {exc}",
                )
            persist(role_id, output)
            return output

        results: list[dict | None] = [None] * len(validated_lenses)
        worker_count = min(len(validated_lenses), self.max_workers)
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = {
                pool.submit(run_lens, lens): idx
                for idx, lens in enumerate(validated_lenses)
            }
            for future, idx in futures.items():
                lens = validated_lenses[idx]
                try:
                    results[idx] = future.result()
                except Exception as exc:  # pragma: no cover - defensive
                    output = synthetic(lens["id"], "lens-error", str(exc))
                    persist(lens["id"], output)
                    results[idx] = output

        lens_entries: list[dict] = []
        defects: list[dict] = []
        applied_patches: list[str] = []
        has_exit1 = False
        has_exit2 = False
        for idx, lens in enumerate(validated_lenses):
            role_id = lens["id"]
            output = results[idx]
            assert output is not None
            out_path = reviews_dir / f"{role_id}.json"
            if not out_path.is_file():
                persist(role_id, output)
            out_rel = self._relative_to_task(task_dir, out_path, "lens_output")
            out_sha = sha256_hex(out_path.read_bytes())
            patch_handle = None
            if output["patch_diff"]:
                patch_path = patches_dir / f"{role_id}.patch"
                if not patch_path.is_file():
                    atomic_write_bytes(
                        patch_path, output["patch_diff"].encode("utf-8")
                    )
                patch_rel = self._relative_to_task(
                    task_dir, patch_path, "lens_patch"
                )
                patch_handle = {
                    "path": patch_rel,
                    "sha256": sha256_hex(patch_path.read_bytes()),
                }
                applied_patches.append(patch_rel)
            lens_entries.append(
                {
                    "role_id": role_id,
                    "mode": lens["mode"],
                    "exit_code": output["exit_code"],
                    "session_id": output["session_id"],
                    "output": {"path": out_rel, "sha256": out_sha},
                    "patch": patch_handle,
                }
            )
            for defect in output["defects"]:
                defects.append(copy.deepcopy(defect))
            if output["exit_code"] == 2:
                has_exit2 = True
            elif output["exit_code"] == 1:
                has_exit1 = True

        expected_exit = 2 if has_exit2 else (1 if has_exit1 else 0)
        status = EXIT_RESULT_MAP[expected_exit]
        bundle = {
            "schema_version": REVIEW_BUNDLE_SCHEMA_VERSION,
            "task_id": task_id,
            "round": round_num,
            "artifact_id": artifact["artifact_id"],
            "commit_sha": commit_sha,
            "snapshot_sha256": snapshot_sha256,
            "producer_session_id": producer_session_id,
            "status": status,
            "lenses": lens_entries,
            "defects": defects,
            "applied_patches": applied_patches,
            "created_at": self._now(),
        }
        validate_review_bundle(bundle, task_dir=task_dir)
        atomic_write_bytes(
            reviews_dir / "bundle.json", canonical_bytes(bundle)
        )
        return copy.deepcopy(bundle)
