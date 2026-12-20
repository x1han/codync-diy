"""Compatibility facade for repository-root ``core/storage.py``."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_STORAGE_PATH = _REPO_ROOT / "core" / "storage.py"
_SPEC = importlib.util.spec_from_file_location(
    "codync_diy_root_core_storage", _STORAGE_PATH
)
if _SPEC is None or _SPEC.loader is None:
    raise RuntimeError(f"cannot load shared storage module: {_STORAGE_PATH}")
_SHARED = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_SHARED)

StorageError = _SHARED.StorageError
StoragePathError = _SHARED.StoragePathError
StorageLockTimeout = _SHARED.StorageLockTimeout
atomic_write_bytes = _SHARED.atomic_write_bytes
resolve_path_checked = _SHARED.resolve_path_checked
path_is_within = _SHARED.path_is_within
file_lock = _SHARED.file_lock

__all__ = [
    "StorageError",
    "StoragePathError",
    "StorageLockTimeout",
    "atomic_write_bytes",
    "resolve_path_checked",
    "path_is_within",
    "file_lock",
]
