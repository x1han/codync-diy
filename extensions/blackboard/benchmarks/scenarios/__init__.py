"""Medium benchmark scenario registry."""

from __future__ import annotations

import importlib
import textwrap

SCENARIO_MODULES = {
    "inventory-ledger": "inventory",
    "scheduler": "scheduler",
    "api-gateway": "api_gateway",
}

SCENARIO_IDS = tuple(SCENARIO_MODULES.keys())


def _merge_spec_extensions(spec: dict) -> None:
    if spec.get("_extensions_applied"):
        return
    for ext in spec.get("extensions", []):
        for path, content in ext.get("files", {}).items():
            spec["files"][path] = content
        for path, content in ext.get("reference_files", {}).items():
            spec["reference_files"][path] = content
        tests_path = f"tests/test_{spec['name']}.py"
        if ext.get("tests"):
            base = textwrap.dedent(spec["files"][tests_path])
            addition = textwrap.dedent(ext["tests"]).lstrip("\n")
            spec["files"][tests_path] = base.rstrip() + "\n\n\n" + addition
        for filename, source in ext.get("hidden_checks", {}).items():
            base = textwrap.dedent(spec["hidden_checks"][filename])
            addition = textwrap.dedent(source).lstrip("\n")
            spec["hidden_checks"][filename] = base.rstrip() + "\n\n\n" + addition
        if ext.get("objective"):
            objective = spec["objective"]
            marker = " Do not modify any file under tests/."
            extra = " " + ext["objective"].strip()
            if marker in objective:
                spec["objective"] = objective.replace(marker, extra + marker)
            else:
                spec["objective"] = objective + extra
    spec["_extensions_applied"] = True


def get_scenario(scenario_id: str) -> dict:
    try:
        module_name = SCENARIO_MODULES[scenario_id]
    except KeyError as exc:
        raise KeyError(
            f"unknown scenario {scenario_id!r}; available: {', '.join(SCENARIO_IDS)}"
        ) from exc
    module = importlib.import_module(f"{__name__}.{module_name}")
    scenario = module.SCENARIO
    for spec in scenario["repos"].values():
        _merge_spec_extensions(spec)
    return scenario


def all_scenarios() -> dict[str, dict]:
    loaded = {}
    for scenario_id in SCENARIO_IDS:
        try:
            loaded[scenario_id] = get_scenario(scenario_id)
        except ModuleNotFoundError:
            continue
    return loaded
