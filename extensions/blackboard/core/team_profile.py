"""Compatibility facade for the repository-root shared profile validator.

The canonical implementation lives in ``core/profile.py`` at the repository
root.  Blackboard imports this module as ``core.team_profile`` because its own
package is also named ``core``; loading the root file explicitly keeps a single
semantic validator while preserving the existing public API and exception
types.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from .errors import AuthorizationError, ValidationError

_REPO_ROOT = Path(__file__).resolve().parents[3]
_PROFILE_PATH = _REPO_ROOT / "core" / "profile.py"
_SPEC = importlib.util.spec_from_file_location(
    "codync_diy_root_core_profile", _PROFILE_PATH
)
if _SPEC is None or _SPEC.loader is None:
    raise RuntimeError(f"cannot load shared profile validator: {_PROFILE_PATH}")
_SHARED = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_SHARED)

TEAM_PROFILE_SCHEMA_ID = _SHARED.TEAM_PROFILE_SCHEMA_ID
RUNTIME_PROFILE_TAG = _SHARED.RUNTIME_PROFILE_TAG
TEAM_PROFILE_SCHEMA_VERSION = _SHARED.TEAM_PROFILE_SCHEMA_VERSION
DEFAULT_TEAM_PROFILE_PATH = _SHARED.DEFAULT_TEAM_PROFILE_PATH
MODES = _SHARED.MODES
DIRECT_PATCH_ALLOWED_GLOBS = _SHARED.DIRECT_PATCH_ALLOWED_GLOBS
LENS_CAPABILITY_MODES = _SHARED.LENS_CAPABILITY_MODES
MODE_CAPABILITIES = _SHARED.MODE_CAPABILITIES
SLUG_RE = _SHARED.SLUG_RE
CAPABILITY_RE = _SHARED.CAPABILITY_RE
IDENTITY_ANCHOR_FIELDS = _SHARED.IDENTITY_ANCHOR_FIELDS
ROLE_ENTRY_FIELDS = _SHARED.ROLE_ENTRY_FIELDS
GOVERNANCE_ROLES = _SHARED.GOVERNANCE_ROLES
GOVERNANCE_MODES = _SHARED.GOVERNANCE_MODES
INTERACTION_MODES = _SHARED.INTERACTION_MODES
OUTREACH_FIELDS = _SHARED.OUTREACH_FIELDS
LEAD_ACTIONS = _SHARED.LEAD_ACTIONS
ADMIN_ACTIONS = _SHARED.ADMIN_ACTIONS
EMERGENCY_ADMIN_ACTIONS = _SHARED.EMERGENCY_ADMIN_ACTIONS


def _translate(fn, *args: Any, **kwargs: Any):
    try:
        return fn(*args, **kwargs)
    except _SHARED.ProfileValidationError as exc:
        raise ValidationError(str(exc)) from exc
    except _SHARED.ProfileAuthorizationError as exc:
        raise AuthorizationError(str(exc)) from exc


def validate_team_profile(profile: Any, *, allow_runtime: bool = True) -> dict:
    return _translate(
        _SHARED.validate_team_profile,
        profile,
        allow_runtime=allow_runtime,
        require_blackboard=True,
    )


def load_team_profile(path: str | Path | None = None, *, required: bool = True) -> dict | None:
    return _translate(_SHARED.load_team_profile, path, required=required)


def governance_mode(profile: dict) -> str:
    return _translate(_SHARED.governance_mode, profile)


def default_commander(profile: dict) -> str:
    return _translate(_SHARED.default_commander, profile)


def validate_identity(profile: dict, identity: Any) -> str:
    return _translate(_SHARED.validate_identity, profile, identity)


def role_of(profile: dict, identity: Any) -> str | None:
    return _translate(_SHARED.role_of, profile, identity)


def authorize_action(
    profile: dict,
    actor_id: Any,
    action: Any,
    control: dict | None = None,
) -> bool:
    return _translate(_SHARED.authorize_action, profile, actor_id, action, control)


__all__ = [
    "TEAM_PROFILE_SCHEMA_ID",
    "RUNTIME_PROFILE_TAG",
    "TEAM_PROFILE_SCHEMA_VERSION",
    "DEFAULT_TEAM_PROFILE_PATH",
    "MODES",
    "DIRECT_PATCH_ALLOWED_GLOBS",
    "LENS_CAPABILITY_MODES",
    "MODE_CAPABILITIES",
    "LEAD_ACTIONS",
    "ADMIN_ACTIONS",
    "EMERGENCY_ADMIN_ACTIONS",
    "validate_team_profile",
    "load_team_profile",
    "governance_mode",
    "default_commander",
    "validate_identity",
    "role_of",
    "authorize_action",
]
