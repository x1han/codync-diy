"""API ratelimit expansion: atomic multi-rule quotas and RateLimit headers."""

QUOTA_REFERENCE = r'''
"""Atomic multi-rule fixed-window quota limiter."""

from __future__ import annotations

from dataclasses import dataclass

from .models import RateLimitError


@dataclass(frozen=True)
class QuotaDecision:
    allowed: bool
    remaining_by_rule: dict
    retry_after_seconds: int
    reset_at: int


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


class QuotaLimiter:
    def __init__(self, rules, window_seconds):
        if not _is_int(window_seconds) or window_seconds <= 0:
            raise RateLimitError("window_seconds must be a positive integer")
        if not isinstance(rules, dict) or not rules:
            raise RateLimitError("rules must be a non-empty dict")
        cleaned = {}
        for name, limit in rules.items():
            if not isinstance(name, str) or not name.strip():
                raise RateLimitError("rule names must be non-empty strings")
            if not _is_int(limit) or limit <= 0:
                raise RateLimitError("rule limits must be positive integers")
            cleaned[name] = limit
        self._rules = tuple(sorted(cleaned.items()))
        self.window_seconds = window_seconds
        self._state = {}

    def _validate_call(self, scope_keys, now, cost):
        if not isinstance(scope_keys, dict):
            raise RateLimitError("scope_keys must be a dict")
        names = {name for name, _ in self._rules}
        if set(scope_keys.keys()) != names:
            raise RateLimitError("scope_keys must contain exactly the rule names")
        for name in names:
            key = scope_keys[name]
            if not isinstance(key, str) or not key.strip():
                raise RateLimitError(f"scope key for {name} must be a non-empty string")
        if not _is_int(now) or now < 0:
            raise RateLimitError("now must be a non-negative integer")
        if not _is_int(cost) or cost < 1:
            raise RateLimitError("cost must be a positive integer")
        min_limit = min(limit for _, limit in self._rules)
        if cost > min_limit:
            raise RateLimitError("cost exceeds a rule limit")

    def allow(self, scope_keys, now, cost=1):
        self._validate_call(scope_keys, now, cost)
        bucket = now // self.window_seconds
        pending = []
        allowed = True
        for name, limit in self._rules:
            key = scope_keys[name]
            state_key = (name, key)
            state = self._state.get(state_key)
            if state is None or state[0] != bucket:
                count = 0
            else:
                count = state[1]
            new_count = count + cost
            pending.append((name, state_key, bucket, new_count, count, limit))
            if new_count > limit:
                allowed = False
        remaining = {}
        if allowed:
            for name, state_key, bucket, new_count, _, limit in pending:
                self._state[state_key] = (bucket, new_count)
                remaining[name] = limit - new_count
        else:
            for name, state_key, bucket, new_count, count, limit in pending:
                remaining[name] = limit - count
        reset_at = (bucket + 1) * self.window_seconds
        retry_after = 0 if allowed else reset_at - now
        return QuotaDecision(
            allowed=allowed,
            remaining_by_rule=remaining,
            retry_after_seconds=retry_after,
            reset_at=reset_at,
        )

    def remaining(self, scope_keys, now):
        self._validate_call(scope_keys, now, 1)
        bucket = now // self.window_seconds
        result = {}
        for name, limit in self._rules:
            state = self._state.get((name, scope_keys[name]))
            if state is None or state[0] != bucket:
                count = 0
            else:
                count = state[1]
            result[name] = limit - count
        return result
'''

HEADERS_REFERENCE = r'''
"""RateLimit policy and response header helpers."""

from __future__ import annotations

import re

from .models import Decision, RateLimitError

_DIGITS = re.compile(r"^[0-9]+$")


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _positive(name, value):
    if not _is_int(value) or value <= 0:
        raise RateLimitError(f"{name} must be a positive integer")
    return value


def policy_header(limit, window_seconds):
    _positive("limit", limit)
    _positive("window_seconds", window_seconds)
    return f"{limit};w={window_seconds}"


def _parse_positive_digits(name, raw):
    if not isinstance(raw, str) or not _DIGITS.match(raw):
        raise RateLimitError(f"{name} must be positive decimal digits")
    value = int(raw)
    if value <= 0:
        raise RateLimitError(f"{name} must be positive")
    return value


def parse_policy_header(value):
    if not isinstance(value, str) or not value.strip():
        raise RateLimitError("policy header must be a non-empty string")
    parts = value.split(";")
    if len(parts) != 2:
        raise RateLimitError("policy header must have exactly two parts")
    limit = _parse_positive_digits("limit", parts[0].strip())
    second = parts[1].strip()
    if not second.startswith("w="):
        raise RateLimitError("policy window part must start with w=")
    window = _parse_positive_digits("window", second[2:])
    return limit, window


def format_headers(limit, decision, *, window_seconds=None, include_policy=True):
    _positive("limit", limit)
    if not isinstance(decision, Decision):
        raise RateLimitError("decision must be a Decision")
    if not _is_int(decision.remaining) or not 0 <= decision.remaining <= limit:
        raise RateLimitError("remaining must be an integer within 0..limit")
    if not _is_int(decision.reset_at) or decision.reset_at < 0:
        raise RateLimitError("reset_at must be a non-negative integer")
    if not _is_int(decision.retry_after_seconds) or decision.retry_after_seconds < 0:
        raise RateLimitError("retry_after_seconds must be a non-negative integer")
    if not isinstance(decision.allowed, bool):
        raise RateLimitError("allowed must be a bool")
    if window_seconds is not None:
        _positive("window_seconds", window_seconds)
    headers = {
        "RateLimit-Limit": str(limit),
        "RateLimit-Remaining": str(decision.remaining),
        "RateLimit-Reset": str(decision.reset_at),
    }
    if include_policy and window_seconds is not None:
        headers["RateLimit-Policy"] = policy_header(limit, window_seconds)
    if not decision.allowed:
        headers["Retry-After"] = str(decision.retry_after_seconds)
    return headers
'''

QUOTA_BUGGY = (
    QUOTA_REFERENCE
    .replace(
        "        if set(scope_keys.keys()) != names:\n            raise RateLimitError(\"scope_keys must contain exactly the rule names\")\n",
        "",
    )
    .replace(
        "        if not _is_int(now) or now < 0:",
        "        if not _is_int(now):",
    )
    .replace(
        "        min_limit = min(limit for _, limit in self._rules)\n        if cost > min_limit:\n            raise RateLimitError(\"cost exceeds a rule limit\")\n",
        "",
    )
    .replace(
        "            pending.append((name, state_key, bucket, new_count, count, limit))\n            if new_count > limit:",
        "            pending.append((name, state_key, bucket, new_count, count, limit))\n            self._state[state_key] = (bucket, new_count)\n            if new_count > limit:",
    )
    .replace(
        "        reset_at = (bucket + 1) * self.window_seconds",
        "        reset_at = bucket * self.window_seconds",
    )
)

HEADERS_BUGGY = (
    HEADERS_REFERENCE
    .replace(
        "    if not decision.allowed:\n        headers[\"Retry-After\"] = str(decision.retry_after_seconds)\n",
        "    headers[\"Retry-After\"] = str(decision.retry_after_seconds)\n",
    )
    .replace(
        "    value = int(raw)\n    if value <= 0:\n        raise RateLimitError(f\"{name} must be positive\")\n    return value",
        "    value = int(raw)\n    return value",
    )
    .replace(
        "    if len(parts) != 2:\n        raise RateLimitError(\"policy header must have exactly two parts\")\n",
        "",
    )
    .replace(
        "    if not _is_int(decision.remaining) or not 0 <= decision.remaining <= limit:",
        "    if not _is_int(decision.remaining) or decision.remaining < 0:",
    )
)

TESTS = r'''

from ratelimit.headers import format_headers, parse_policy_header, policy_header


class RatelimitExpansionTests(unittest.TestCase):
    def test_policy_header_format_parse_roundtrip(self):
        self.assertEqual(policy_header(100, 60), "100;w=60")
        self.assertEqual(parse_policy_header("100;w=60"), (100, 60))
        self.assertEqual(parse_policy_header(" 100 ; w=60 "), (100, 60))
        for bad in [
            "",
            "100",
            "100;w=0",
            "0;w=60",
            "100;x=60",
            "100;w=60;extra=1",
            "100; w = 60",
            "100;w=-1",
            "100;w=60s",
            "abc;w=60",
            ";w=60",
            None,
        ]:
            with self.assertRaises(RateLimitError):
                parse_policy_header(bad)
        for args in [(0, 60), (10, 0), (True, 60), (10, False), (10.0, 60)]:
            with self.assertRaises(RateLimitError):
                policy_header(*args)

    def test_format_headers_allowed_and_denied(self):
        allowed = Decision(True, 7, 0, 60)
        headers = format_headers(10, allowed, window_seconds=60)
        self.assertEqual(
            headers,
            {
                "RateLimit-Limit": "10",
                "RateLimit-Remaining": "7",
                "RateLimit-Reset": "60",
                "RateLimit-Policy": "10;w=60",
            },
        )
        self.assertEqual(
            format_headers(10, allowed),
            {"RateLimit-Limit": "10", "RateLimit-Remaining": "7", "RateLimit-Reset": "60"},
        )
        self.assertEqual(
            format_headers(10, allowed, window_seconds=60, include_policy=False),
            {"RateLimit-Limit": "10", "RateLimit-Remaining": "7", "RateLimit-Reset": "60"},
        )
        denied = Decision(False, 0, 4, 60)
        self.assertEqual(
            format_headers(10, denied, window_seconds=60),
            {
                "RateLimit-Limit": "10",
                "RateLimit-Remaining": "0",
                "RateLimit-Reset": "60",
                "RateLimit-Policy": "10;w=60",
                "Retry-After": "4",
            },
        )

    def test_format_headers_validation(self):
        good = Decision(True, 1, 0, 5)
        for limit, decision, kwargs in [
            (0, good, {}),
            (True, good, {}),
            (5, object(), {}),
            (5, Decision(True, 6, 0, 5), {}),
            (5, Decision(True, -1, 0, 5), {}),
            (5, Decision(True, 1, -1, 5), {}),
            (5, Decision(True, 1, 0, -1), {}),
            (5, Decision("yes", 1, 0, 5), {}),
            (5, good, {"window_seconds": 0}),
            (5, good, {"window_seconds": True}),
        ]:
            with self.assertRaises(RateLimitError):
                format_headers(limit, decision, **kwargs)
'''

HIDDEN = r'''

from ratelimit.headers import format_headers, parse_policy_header, policy_header


def check_policy_header_edges():
    assert policy_header(1, 1) == "1;w=1"
    assert parse_policy_header("1;w=1") == (1, 1)
    assert parse_policy_header(" 1;w=2 ") == (1, 2)
    for bad in ["", "1", "1;w=0", "0;w=1", "1;x=1", "1;w=1;b=2", "1;w=01.0", "1;w=-1", None, 5]:
        try:
            parse_policy_header(bad)
        except RateLimitError:
            continue
        raise AssertionError(f"expected policy rejection for {bad!r}")
    try:
        policy_header(True, 5)
    except RateLimitError:
        pass
    else:
        raise AssertionError("bool limit accepted")
    return "policy header validation"


def check_headers_allowed_denied_and_validation():
    allowed = Decision(True, 4, 0, 30)
    assert format_headers(5, allowed, window_seconds=30) == {
        "RateLimit-Limit": "5",
        "RateLimit-Remaining": "4",
        "RateLimit-Reset": "30",
        "RateLimit-Policy": "5;w=30",
    }
    assert "Retry-After" not in format_headers(5, allowed, window_seconds=30)
    denied = Decision(False, 0, 7, 30)
    headers = format_headers(5, denied, window_seconds=30)
    assert headers["Retry-After"] == "7"
    assert headers["RateLimit-Policy"] == "5;w=30"
    assert format_headers(5, allowed, window_seconds=30, include_policy=False) == {
        "RateLimit-Limit": "5",
        "RateLimit-Remaining": "4",
        "RateLimit-Reset": "30",
    }
    bad_cases = [
        (0, allowed, {}),
        (5, Decision(True, 6, 0, 30), {}),
        (5, Decision(True, 1, -1, 30), {}),
        (5, Decision(True, 1, 0, -2), {}),
        (5, allowed, {"window_seconds": -1}),
        (5, allowed, {"window_seconds": False}),
    ]
    for limit, decision, kwargs in bad_cases:
        try:
            format_headers(limit, decision, **kwargs)
        except RateLimitError:
            continue
        raise AssertionError(f"expected header validation rejection for {limit}/{decision}/{kwargs}")
    return "headers allowed, denied and validation"
'''

EXTENSION = {
    "files": {
        "ratelimit/headers.py": HEADERS_BUGGY,
    },
    "reference_files": {
        "ratelimit/headers.py": HEADERS_REFERENCE,
    },
    "tests": TESTS,
    "hidden_checks": {"ratelimit_hidden.py": HIDDEN},
    "objective": (
        "headers.policy_header formats '<limit>;w=<window>' for positive ints, parse_policy_header strictly parses "
        "two semicolon parts (trimmed, w= positive digits) returning (limit, window) and raising RateLimitError "
        "otherwise; format_headers(limit, decision, window_seconds=None, include_policy=True) validates limit, "
        "Decision fields, optional window, returns RateLimit-Limit/Remaining/Reset, adds RateLimit-Policy only when "
        "include_policy and window_seconds given, and adds Retry-After only on denied decisions."
    ),
}
