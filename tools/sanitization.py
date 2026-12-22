#!/usr/bin/env python3
"""Public-repository sanitization scan (stdlib only).

The forbidden-token pattern is base64-encoded so this file and the CI
workflow never contain a literal internal token.  Run directly:

    python3 tools/sanitization.py .
"""

from __future__ import annotations

import base64
import os
import re
import sys
from pathlib import Path

# Existing internal tokens plus the v0.6.0 additions (encoded).
FORBIDDEN_PATTERN_B64 = (
    "c0FJdHVybnxkZXZhbCzlhrDnrrHkuInljLp8XGJFdmVcYnxcYklyZW5cYnxcYk9yZW5c"
    "YnxcYktzaVxifFxiRmllblxifFxiU2llblxifFxiQm9cYnxcYkFHRU5UU1wubWFuYWdl"
    "XGJ8XGJYYXNpXGJ8XGJYaSBIYW5cYg=="
)
SKIP_DIRS = frozenset(
    {".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".venv"}
)
SKIP_SUFFIXES = frozenset({".pyc", ".pyo"})


def forbidden_pattern() -> str:
    return base64.b64decode(FORBIDDEN_PATTERN_B64).decode("utf-8")


def forbidden_regex() -> re.Pattern:
    return re.compile(forbidden_pattern())


def iter_text_files(root: Path):
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(files):
            path = Path(current) / name
            if path.suffix in SKIP_SUFFIXES:
                continue
            try:
                data = path.read_bytes()
            except OSError:
                continue
            if b"\x00" in data:
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                continue
            yield path, text


def scan_text(text: str, rel_path: str = "<text>") -> list[str]:
    regex = forbidden_regex()
    findings: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if regex.search(line):
            findings.append(f"{rel_path}:{lineno}: {line[:160]}")
    return findings


def scan_root(root: str | os.PathLike = ".") -> list[str]:
    base = Path(root)
    findings: list[str] = []
    for path, text in iter_text_files(base):
        rel = path.relative_to(base).as_posix()
        findings.extend(scan_text(text, rel))
    return findings


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    root = args[0] if args else "."
    findings = scan_root(root)
    if findings:
        print("\n".join(findings))
        print(
            "::error::sanitization gate failed: internal names/paths found in public files"
        )
        return 1
    print("sanitization gate: clean")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
