"""Compatibility facade for repository-root ``core/protocol.py``."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_PROTOCOL_PATH = _REPO_ROOT / "core" / "protocol.py"
_SPEC = importlib.util.spec_from_file_location(
    "codync_diy_root_core_protocol", _PROTOCOL_PATH
)
if _SPEC is None or _SPEC.loader is None:
    raise RuntimeError(f"cannot load shared protocol module: {_PROTOCOL_PATH}")
_SHARED = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_SHARED)

EXIT_OK = _SHARED.EXIT_OK
EXIT_BLOCK = _SHARED.EXIT_BLOCK
EXIT_UNDECIDABLE = _SHARED.EXIT_UNDECIDABLE
EXIT_RESULT_MAP = _SHARED.EXIT_RESULT_MAP
RESULT_EXIT_MAP = _SHARED.RESULT_EXIT_MAP
MAX_BRIEF_LENGTH = _SHARED.MAX_BRIEF_LENGTH
SELF_REVIEW_MARKER = _SHARED.SELF_REVIEW_MARKER
ProtocolError = _SHARED.ProtocolError
short_sha = _SHARED.short_sha
format_brief = _SHARED.format_brief
format_done_frame = _SHARED.format_done_frame
envelope = _SHARED.envelope
exit_code_for_status = _SHARED.exit_code_for_status
validate_defect = _SHARED.validate_defect
validate_lens_output = _SHARED.validate_lens_output
has_lens_self_review_marker = _SHARED.has_lens_self_review_marker
verify_lens_self_review_exit2 = _SHARED.verify_lens_self_review_exit2

__all__ = [
    "EXIT_OK",
    "EXIT_BLOCK",
    "EXIT_UNDECIDABLE",
    "EXIT_RESULT_MAP",
    "RESULT_EXIT_MAP",
    "MAX_BRIEF_LENGTH",
    "SELF_REVIEW_MARKER",
    "ProtocolError",
    "short_sha",
    "format_brief",
    "format_done_frame",
    "envelope",
    "exit_code_for_status",
    "validate_defect",
    "validate_lens_output",
    "has_lens_self_review_marker",
    "verify_lens_self_review_exit2",
]
