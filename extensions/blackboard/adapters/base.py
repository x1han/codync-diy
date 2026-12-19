"""Thin adapter interfaces. Core never imports this package."""

from __future__ import annotations

import shlex
from typing import Any


class DeliveryUncertain(Exception):
    """Transport was attempted (or accepted) but the outcome is uncertain."""


class BaseAdapter:
    """Interface implemented by CLI, outreach, and test adapters."""

    def spawn_subagent(
        self,
        role: str,
        *,
        task: Any,
        state: dict,
        attempt_id: str,
        sandbox_dir: str | None = None,
        spec: dict | None = None,
        artifact: dict | None = None,
    ) -> dict:
        raise NotImplementedError

    def notify_human(self, event_id: str, task_id: str, state: dict, brief: str) -> None:
        raise NotImplementedError

    def ask_decision(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError


def as_command_list(command: Any) -> list[str]:
    """Accept either an argv sequence or a shell-like string."""
    if isinstance(command, str):
        return shlex.split(command)
    if isinstance(command, (list, tuple)):
        items = [str(item) for item in command]
        if not items:
            raise ValueError("command sequence must not be empty")
        return items
    raise TypeError("command must be a string or a sequence of arguments")
