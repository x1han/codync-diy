"""Scenario 3 repository: fixed/sliding rate limiters and tiers."""

REPO = {
    "name": "ratelimit",
    "package": "ratelimit",
    "task_id": "medium-api-ratelimit",
    "title": "Fix fixed/sliding rate limiters, retry timing, and tier parsing",
    "objective": (
        "Fix the ratelimit package. All limit/window/cost/now values are non-bool integers; limit and "
        "window_seconds must be positive, now >= 0, cost >= 1 and cost <= limit, keys must be non-empty "
        "strings, otherwise RateLimitError is raised. Decision has allowed, remaining, "
        "retry_after_seconds, reset_at. FixedWindowLimiter(limit, window_seconds).allow(key, now, cost=1) "
        "uses buckets now//window_seconds: counts reset at the bucket boundary; an allowed request adds cost "
        "and returns allowed=True, remaining=limit-new_count, retry_after_seconds=0, reset_at=(bucket+1)*window; "
        "a denied request does not mutate state and returns allowed=False, remaining=limit-current_count, "
        "retry_after_seconds=reset_at-now, reset_at=(bucket+1)*window. Separate keys have independent state. "
        "SlidingWindowLimiter(limit, window_seconds).allow(key, now, cost=1) keeps weighted events active "
        "while ts > now-window_seconds (an event at exactly ts == now-window_seconds has expired); an allowed "
        "request records cost at now and returns remaining=limit-new_total, retry_after_seconds=0, "
        "reset_at=oldest_active_ts+window_seconds; a denied request does not mutate state, has "
        "remaining=limit-current_total, and computes the smallest retry_after_seconds >= 1 such that after "
        "aging out enough oldest events (in timestamp order, cumulative weights) the request of size cost "
        "fits, with reset_at=now+retry_after_seconds. tier.TieredLimiter(limits_by_tier) validates a mapping "
        "of non-empty tier names to (limit, window_seconds) pairs with positive non-bool ints and maintains "
        "independent fixed-window state per tier and key; allow(tier, key, now, cost=1) raises "
        "RateLimitError for an unknown tier and otherwise delegates fixed-window semantics. "
        "tier.parse_rate(spec) parses a string 'limit/window_seconds' with optional surrounding spaces "
        "around the slash into (int, int), requiring positive values and rejecting all other shapes. "
        "budget.TokenBucketLimiter(capacity, refill_tokens, interval_seconds, initial_tokens=None) validates "
        "positive non-bool ints for capacity/refill/interval and initial_tokens (default capacity) in [0, "
        "capacity]; each key has an independent bucket storing exact fractional tokens and last timestamp. "
        "allow(key, now, cost=1) rejects negative/bool/non-int now, cost outside [1, capacity], empty keys, "
        "and now earlier than that key's last timestamp; it refills by elapsed*refill_tokens/interval_seconds "
        "capped at capacity; if tokens >= cost it consumes cost and returns remaining=floor(tokens_after), "
        "retry_after_seconds=0, reset_at=now+ceil((capacity-tokens_after)*interval_seconds/refill_tokens); "
        "otherwise it keeps tokens at now (no consumption) and returns remaining=floor(tokens), "
        "retry_after_seconds=ceil((cost-tokens)*interval_seconds/refill_tokens), reset_at=now+retry. "
        "Do not modify any file under tests/."
    ),
    "files": {
        ".gitignore": r'''
__pycache__/
*.pyc
.pytest_cache/
''',
        "README.md": r'''
# ratelimit

Deterministic fixed-window and sliding-window rate limiters with tiered limits.

Acceptance command: `python3 -m unittest discover -s tests`
''',
        "ratelimit/__init__.py": r'''
from .budget import TokenBucketLimiter
from .fixed import FixedWindowLimiter
from .models import Decision, RateLimitError
from .sliding import SlidingWindowLimiter
from .tier import TieredLimiter, parse_rate

__all__ = [
    "Decision",
    "FixedWindowLimiter",
    "RateLimitError",
    "SlidingWindowLimiter",
    "TieredLimiter",
    "TokenBucketLimiter",
    "parse_rate",
]
''',
        "ratelimit/models.py": r'''
"""Rate limit models."""

from __future__ import annotations

from dataclasses import dataclass


class RateLimitError(ValueError):
    """Raised when limiter configuration or a request is invalid."""


@dataclass(frozen=True)
class Decision:
    allowed: bool
    remaining: int
    retry_after_seconds: int
    reset_at: int
''',
        "ratelimit/fixed.py": r'''
"""Fixed-window limiter."""

from __future__ import annotations

from .models import Decision, RateLimitError


class FixedWindowLimiter:
    def __init__(self, limit, window_seconds):
        self.limit = limit
        self.window_seconds = window_seconds
        self._counts = {}

    def allow(self, key, now, cost=1):
        current = self._counts.get(key, 0)
        new_count = current + cost
        self._counts[key] = new_count
        allowed = new_count <= self.limit
        return Decision(
            allowed=allowed,
            remaining=max(0, self.limit - new_count),
            retry_after_seconds=0 if allowed else self.window_seconds,
            reset_at=now + self.window_seconds,
        )
''',
        "ratelimit/sliding.py": r'''
"""Sliding-window limiter."""

from __future__ import annotations

from .models import Decision, RateLimitError


class SlidingWindowLimiter:
    def __init__(self, limit, window_seconds):
        self.limit = limit
        self.window_seconds = window_seconds
        self._events = {}

    def allow(self, key, now, cost=1):
        events = self._events.setdefault(key, [])
        total = sum(weight for _, weight in events)
        if total + cost <= self.limit:
            events.append([now, cost])
            return Decision(
                allowed=True,
                remaining=self.limit - total - cost,
                retry_after_seconds=0,
                reset_at=now + self.window_seconds,
            )
        return Decision(
            allowed=False,
            remaining=self.limit - total,
            retry_after_seconds=self.window_seconds,
            reset_at=now + self.window_seconds,
        )
''',
        "ratelimit/budget.py": r'''
"""Token-bucket budget limiter."""

from __future__ import annotations

from .models import Decision, RateLimitError


class TokenBucketLimiter:
    def __init__(self, capacity, refill_tokens, interval_seconds, initial_tokens=None):
        self.capacity = capacity
        self.refill_tokens = refill_tokens
        self.interval_seconds = interval_seconds
        self.initial_tokens = capacity if initial_tokens is None else initial_tokens
        self._state = {}

    def allow(self, key, now, cost=1):
        tokens, last = self._state.get(key, (float(self.initial_tokens), now))
        elapsed = max(0, now - last)
        tokens = min(
            float(self.capacity),
            tokens + elapsed * self.refill_tokens / self.interval_seconds,
        )
        if tokens >= cost:
            tokens -= cost
            self._state[key] = (tokens, now)
            return Decision(
                allowed=True,
                remaining=int(self.capacity - tokens),
                retry_after_seconds=0,
                reset_at=now,
            )
        self._state[key] = (tokens, now)
        return Decision(
            allowed=False,
            remaining=int(tokens),
            retry_after_seconds=self.interval_seconds,
            reset_at=now + self.interval_seconds,
        )
''',
        "ratelimit/tier.py": r'''
"""Tiered limits and rate parsing."""

from __future__ import annotations

from .fixed import FixedWindowLimiter
from .models import Decision, RateLimitError


def parse_rate(spec):
    parts = str(spec).split("/")
    if len(parts) != 2:
        raise RateLimitError("rate must be limit/window")
    return int(parts[0]), int(parts[1])


class TieredLimiter:
    def __init__(self, limits_by_tier):
        self.limits_by_tier = dict(limits_by_tier)
        self._limiter = FixedWindowLimiter(10**9, 1)

    def allow(self, tier, key, now, cost=1):
        return self._limiter.allow(key, now, cost)
''',
        "tests/test_ratelimit.py": r'''
import unittest

from ratelimit import (
    Decision,
    FixedWindowLimiter,
    RateLimitError,
    SlidingWindowLimiter,
    TieredLimiter,
    TokenBucketLimiter,
    parse_rate,
)


class FixedWindowTests(unittest.TestCase):
    def test_validation(self):
        for limit, window in [(0, 60), (-1, 60), (True, 60), (5, 0), (5, -1), (5, True), (5.0, 60)]:
            with self.assertRaises(RateLimitError):
                FixedWindowLimiter(limit, window)
        limiter = FixedWindowLimiter(3, 60)
        for args in [
            ("", 0, 1),
            (None, 0, 1),
            ("u", -1, 1),
            ("u", True, 1),
            ("u", 0, 0),
            ("u", 0, -1),
            ("u", 0, True),
            ("u", 0, 4),
        ]:
            with self.assertRaises(RateLimitError):
                limiter.allow(*args)

    def test_basic_allow_deny_without_mutation(self):
        limiter = FixedWindowLimiter(3, 60)
        self.assertEqual(limiter.allow("u", 0), Decision(True, 2, 0, 60))
        self.assertEqual(limiter.allow("u", 10), Decision(True, 1, 0, 60))
        self.assertEqual(limiter.allow("u", 20, cost=2), Decision(False, 1, 40, 60))
        self.assertEqual(limiter.allow("u", 59), Decision(True, 0, 0, 60))
        self.assertEqual(limiter.allow("u", 59), Decision(False, 0, 1, 60))

    def test_bucket_reset_and_key_isolation(self):
        limiter = FixedWindowLimiter(2, 60)
        self.assertTrue(limiter.allow("a", 0).allowed)
        self.assertTrue(limiter.allow("a", 1).allowed)
        self.assertFalse(limiter.allow("a", 2).allowed)
        self.assertEqual(limiter.allow("b", 2), Decision(True, 1, 0, 60))
        self.assertEqual(limiter.allow("a", 60), Decision(True, 1, 0, 120))
        self.assertEqual(limiter.allow("a", 119), Decision(True, 0, 0, 120))
        self.assertEqual(limiter.allow("a", 120), Decision(True, 1, 0, 180))


class SlidingWindowTests(unittest.TestCase):
    def test_validation(self):
        for limit, window in [(0, 60), (True, 60), (5, 0), (5, True)]:
            with self.assertRaises(RateLimitError):
                SlidingWindowLimiter(limit, window)
        limiter = SlidingWindowLimiter(2, 60)
        for args in [("", 0), ("u", -1), ("u", True), ("u", 0, 0), ("u", 0, 3)]:
            with self.assertRaises(RateLimitError):
                limiter.allow(*args)

    def test_basic_window_expiry_boundary(self):
        limiter = SlidingWindowLimiter(3, 60)
        self.assertEqual(limiter.allow("u", 0), Decision(True, 2, 0, 60))
        self.assertEqual(limiter.allow("u", 10), Decision(True, 1, 0, 60))
        self.assertEqual(limiter.allow("u", 20, cost=2), Decision(False, 1, 40, 60))
        self.assertEqual(limiter.allow("u", 59), Decision(True, 0, 0, 60))
        self.assertEqual(limiter.allow("u", 60), Decision(True, 0, 0, 70))
        self.assertEqual(limiter.allow("u", 60, cost=2), Decision(False, 0, 59, 119))

    def test_weighted_retry_after_multiple_events(self):
        limiter = SlidingWindowLimiter(3, 60)
        self.assertTrue(limiter.allow("u", 100).allowed)
        self.assertTrue(limiter.allow("u", 110).allowed)
        self.assertTrue(limiter.allow("u", 120).allowed)
        decision = limiter.allow("u", 125, cost=2)
        self.assertEqual(decision, Decision(False, 0, 45, 170))
        self.assertEqual(limiter.allow("u", 170, cost=2), Decision(True, 0, 0, 180))
        self.assertTrue(limiter.allow("x", 125).allowed)

    def test_same_timestamp_accumulates(self):
        limiter = SlidingWindowLimiter(3, 30)
        self.assertEqual(limiter.allow("u", 5), Decision(True, 2, 0, 35))
        self.assertEqual(limiter.allow("u", 5, cost=2), Decision(True, 0, 0, 35))
        self.assertEqual(limiter.allow("u", 34, cost=1), Decision(False, 0, 1, 35))
        self.assertEqual(limiter.allow("u", 35, cost=1), Decision(True, 2, 0, 65))


class TierTests(unittest.TestCase):
    def test_tiers_are_independent_fixed_windows(self):
        limiter = TieredLimiter({"free": (2, 60), "pro": (5, 60)})
        self.assertEqual(limiter.allow("free", "u", 0), Decision(True, 1, 0, 60))
        self.assertEqual(limiter.allow("pro", "u", 0), Decision(True, 4, 0, 60))
        self.assertEqual(limiter.allow("free", "u", 1), Decision(True, 0, 0, 60))
        self.assertFalse(limiter.allow("free", "u", 2).allowed)
        self.assertTrue(limiter.allow("pro", "u", 1).allowed)
        self.assertTrue(limiter.allow("free", "v", 1).allowed)
        with self.assertRaises(RateLimitError):
            limiter.allow("unknown", "u", 0)
        with self.assertRaises(RateLimitError):
            TieredLimiter({"free": (0, 60)})
        with self.assertRaises(RateLimitError):
            TieredLimiter({"": (1, 60)})

    def test_parse_rate(self):
        self.assertEqual(parse_rate("10/60"), (10, 60))
        self.assertEqual(parse_rate(" 10 / 60 "), (10, 60))
        for bad in ["10", "10/60/1", "0/60", "10/0", "-1/60", "ten/60", "", 10, None]:
            with self.assertRaises(RateLimitError):
                parse_rate(bad)


class TokenBucketTests(unittest.TestCase):
    def test_token_bucket_validation(self):
        for args in [
            (0, 1, 1),
            (1, 0, 1),
            (1, 1, 0),
            (True, 1, 1),
            (1, True, 1),
            (1, 1, True),
            (1, 1, 1, 2),
            (1, 1, 1, -1),
            (1, 1, 1, True),
        ]:
            with self.assertRaises(RateLimitError):
                TokenBucketLimiter(*args)
        limiter = TokenBucketLimiter(5, 2, 10, 3)
        for args in [
            ("", 0, 1),
            (" ", 0, 1),
            ("u", -1, 1),
            ("u", True, 1),
            ("u", 0, 0),
            ("u", 0, 6),
        ]:
            with self.assertRaises(RateLimitError):
                limiter.allow(*args)

    def test_token_bucket_allowed_refill_remaining(self):
        limiter = TokenBucketLimiter(5, 2, 10)
        self.assertEqual(limiter.allow("u", 0, 3), Decision(True, 2, 0, 15))
        self.assertEqual(limiter.allow("u", 10, 1), Decision(True, 3, 0, 20))
        self.assertEqual(limiter.allow("u", 10, 4), Decision(False, 3, 5, 15))
        self.assertEqual(limiter.allow("u", 15, 4), Decision(True, 0, 0, 40))

    def test_token_bucket_fractional_refill_and_retry(self):
        limiter = TokenBucketLimiter(2, 1, 3, 0)
        self.assertEqual(limiter.allow("u", 0, 1), Decision(False, 0, 3, 3))
        self.assertEqual(limiter.allow("u", 1, 1), Decision(False, 0, 2, 3))
        self.assertEqual(limiter.allow("u", 3, 1), Decision(True, 0, 0, 9))
        self.assertEqual(limiter.allow("u", 3, 2), Decision(False, 0, 6, 9))

    def test_token_bucket_initial_partial_and_backwards_time(self):
        limiter = TokenBucketLimiter(4, 1, 4, 2)
        self.assertEqual(limiter.allow("u", 0, 2), Decision(True, 0, 0, 16))
        self.assertEqual(limiter.allow("u", 0, 1), Decision(False, 0, 4, 4))
        self.assertEqual(limiter.allow("u", 5, 1), Decision(True, 0, 0, 20))
        with self.assertRaises(RateLimitError):
            limiter.allow("u", 4, 1)

    def test_token_bucket_keys_isolated_and_zero_initial(self):
        limiter = TokenBucketLimiter(2, 1, 1, 0)
        self.assertEqual(limiter.allow("a", 0), Decision(False, 0, 1, 1))
        self.assertEqual(limiter.allow("b", 0), Decision(False, 0, 1, 1))
        self.assertEqual(limiter.allow("a", 1), Decision(True, 0, 0, 3))
        self.assertEqual(limiter.allow("b", 1), Decision(True, 0, 0, 3))
        self.assertFalse(limiter.allow("c", 5).allowed)

    def test_token_bucket_initial_bounds_and_bool_call_args(self):
        for initial in [True, 1.5]:
            with self.assertRaises(RateLimitError):
                TokenBucketLimiter(2, 1, 1, initial)
        limiter = TokenBucketLimiter(2, 1, 1)
        for args in [("u", 0, True), ("u", 0, 1.5), ("u", 1.5, 1)]:
            with self.assertRaises(RateLimitError):
                limiter.allow(*args)


if __name__ == "__main__":
    unittest.main()
''',
    },
    "reference_files": {
        "ratelimit/fixed.py": r'''
"""Fixed-window limiter."""

from __future__ import annotations

from .models import Decision, RateLimitError


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_config(limit, window_seconds):
    if not _is_int(limit) or limit <= 0:
        raise RateLimitError("limit must be a positive integer")
    if not _is_int(window_seconds) or window_seconds <= 0:
        raise RateLimitError("window_seconds must be a positive integer")


def _validate_call(key, now, cost, limit):
    if not isinstance(key, str) or not key.strip():
        raise RateLimitError("key must be a non-empty string")
    if not _is_int(now) or now < 0:
        raise RateLimitError("now must be a non-negative integer")
    if not _is_int(cost) or cost < 1 or cost > limit:
        raise RateLimitError("cost must be an integer in [1, limit]")


class FixedWindowLimiter:
    def __init__(self, limit, window_seconds):
        _validate_config(limit, window_seconds)
        self.limit = limit
        self.window_seconds = window_seconds
        self._buckets = {}

    def allow(self, key, now, cost=1):
        _validate_call(key, now, cost, self.limit)
        bucket = now // self.window_seconds
        reset_at = (bucket + 1) * self.window_seconds
        stored_bucket, count = self._buckets.get(key, (bucket, 0))
        if stored_bucket != bucket:
            count = 0
        if count + cost <= self.limit:
            new_count = count + cost
            self._buckets[key] = (bucket, new_count)
            return Decision(
                allowed=True,
                remaining=self.limit - new_count,
                retry_after_seconds=0,
                reset_at=reset_at,
            )
        self._buckets[key] = (bucket, count)
        return Decision(
            allowed=False,
            remaining=self.limit - count,
            retry_after_seconds=reset_at - now,
            reset_at=reset_at,
        )
''',
        "ratelimit/sliding.py": r'''
"""Sliding-window limiter."""

from __future__ import annotations

from .fixed import _is_int, _validate_config
from .models import Decision, RateLimitError


class SlidingWindowLimiter:
    def __init__(self, limit, window_seconds):
        _validate_config(limit, window_seconds)
        self.limit = limit
        self.window_seconds = window_seconds
        self._events = {}

    def _validate(self, key, now, cost):
        if not isinstance(key, str) or not key.strip():
            raise RateLimitError("key must be a non-empty string")
        if not _is_int(now) or now < 0:
            raise RateLimitError("now must be a non-negative integer")
        if not _is_int(cost) or cost < 1 or cost > self.limit:
            raise RateLimitError("cost must be an integer in [1, limit]")

    def allow(self, key, now, cost=1):
        self._validate(key, now, cost)
        threshold = now - self.window_seconds
        events = [
            [ts, weight]
            for ts, weight in self._events.get(key, [])
            if ts > threshold
        ]
        total = sum(weight for _, weight in events)
        if total + cost <= self.limit:
            if events and events[-1][0] == now:
                events[-1][1] += cost
            else:
                events.append([now, cost])
                events.sort(key=lambda item: item[0])
            self._events[key] = events
            return Decision(
                allowed=True,
                remaining=self.limit - total - cost,
                retry_after_seconds=0,
                reset_at=events[0][0] + self.window_seconds,
            )
        self._events[key] = events
        needed = total + cost - self.limit
        freed = 0
        retry_after = None
        for ts, weight in events:
            freed += weight
            if freed >= needed:
                retry_after = ts + self.window_seconds - now
                break
        if retry_after is None:
            retry_after = self.window_seconds
        retry_after = max(1, retry_after)
        return Decision(
            allowed=False,
            remaining=self.limit - total,
            retry_after_seconds=retry_after,
            reset_at=now + retry_after,
        )
''',
        "ratelimit/budget.py": r'''
"""Token-bucket budget limiter."""

from __future__ import annotations

import math
from fractions import Fraction

from .fixed import _is_int
from .models import Decision, RateLimitError


class TokenBucketLimiter:
    def __init__(self, capacity, refill_tokens, interval_seconds, initial_tokens=None):
        if not _is_int(capacity) or capacity <= 0:
            raise RateLimitError("capacity must be a positive integer")
        if not _is_int(refill_tokens) or refill_tokens <= 0:
            raise RateLimitError("refill_tokens must be a positive integer")
        if not _is_int(interval_seconds) or interval_seconds <= 0:
            raise RateLimitError("interval_seconds must be a positive integer")
        if initial_tokens is None:
            initial_tokens = capacity
        if not _is_int(initial_tokens) or not 0 <= initial_tokens <= capacity:
            raise RateLimitError("initial_tokens must be an integer in [0, capacity]")
        self.capacity = capacity
        self.refill_tokens = refill_tokens
        self.interval_seconds = interval_seconds
        self.initial_tokens = initial_tokens
        self._state = {}

    def _validate_call(self, key, now, cost):
        if not isinstance(key, str) or not key.strip():
            raise RateLimitError("key must be a non-empty string")
        if not _is_int(now) or now < 0:
            raise RateLimitError("now must be a non-negative integer")
        if not _is_int(cost) or cost < 1 or cost > self.capacity:
            raise RateLimitError("cost must be an integer in [1, capacity]")

    def allow(self, key, now, cost=1):
        self._validate_call(key, now, cost)
        if key in self._state:
            tokens, last = self._state[key]
            if now < last:
                raise RateLimitError("now must be non-decreasing per key")
        else:
            tokens, last = Fraction(self.initial_tokens), now
        elapsed = now - last
        refilled = tokens + Fraction(
            elapsed * self.refill_tokens, self.interval_seconds
        )
        tokens = min(Fraction(self.capacity), refilled)
        if tokens >= cost:
            tokens_after = tokens - cost
            self._state[key] = (tokens_after, now)
            full_wait = (Fraction(self.capacity) - tokens_after) * Fraction(
                self.interval_seconds, self.refill_tokens
            )
            return Decision(
                allowed=True,
                remaining=int(tokens_after),
                retry_after_seconds=0,
                reset_at=now + math.ceil(full_wait),
            )
        self._state[key] = (tokens, now)
        wait = (Fraction(cost) - tokens) * Fraction(
            self.interval_seconds, self.refill_tokens
        )
        retry_after = max(1, math.ceil(wait))
        return Decision(
            allowed=False,
            remaining=int(tokens),
            retry_after_seconds=retry_after,
            reset_at=now + retry_after,
        )
''',
        "ratelimit/tier.py": r'''
"""Tiered limits and rate parsing."""

from __future__ import annotations

import re

from .fixed import FixedWindowLimiter, _is_int
from .models import Decision, RateLimitError

_RATE_RE = re.compile(r"^\s*(\d+)\s*/\s*(\d+)\s*$")


def parse_rate(spec):
    if not isinstance(spec, str):
        raise RateLimitError("rate spec must be a string")
    match = _RATE_RE.match(spec)
    if not match:
        raise RateLimitError(f"invalid rate spec: {spec!r}")
    limit = int(match.group(1))
    window = int(match.group(2))
    if limit <= 0 or window <= 0:
        raise RateLimitError("rate values must be positive")
    return limit, window


class TieredLimiter:
    def __init__(self, limits_by_tier):
        if not isinstance(limits_by_tier, dict) or not limits_by_tier:
            raise RateLimitError("limits_by_tier must be a non-empty dict")
        self._limiters = {}
        for tier, config in limits_by_tier.items():
            if not isinstance(tier, str) or not tier.strip():
                raise RateLimitError("tier name must be a non-empty string")
            if not isinstance(config, (tuple, list)) or len(config) != 2:
                raise RateLimitError("tier config must be (limit, window_seconds)")
            limit, window = config
            if not _is_int(limit) or not _is_int(window) or limit <= 0 or window <= 0:
                raise RateLimitError("tier config values must be positive integers")
            self._limiters[tier] = FixedWindowLimiter(limit, window)

    def allow(self, tier, key, now, cost=1):
        limiter = self._limiters.get(tier)
        if limiter is None:
            raise RateLimitError(f"unknown tier: {tier!r}")
        return limiter.allow(key, now, cost)
''',
    },
    "hidden_checks": {
        "ratelimit_hidden.py": r'''
from ratelimit import (
    Decision,
    FixedWindowLimiter,
    RateLimitError,
    SlidingWindowLimiter,
    TieredLimiter,
    TokenBucketLimiter,
    parse_rate,
)


def check_config_and_argument_validation():
    bad_configs = [
        (0, 60), (-1, 60), (True, 60), (2.0, 60), (5, 0), (5, -1), (5, True), (5, 2.5),
    ]
    for cls in (FixedWindowLimiter, SlidingWindowLimiter):
        for args in bad_configs:
            try:
                cls(*args)
            except RateLimitError:
                continue
            raise AssertionError(f"{cls.__name__} accepted {args}")
        limiter = cls(3, 60)
        for args in [
            ("", 0, 1), (" ", 0, 1), (None, 0, 1), ("u", -1, 1), ("u", True, 1),
            ("u", 1.5, 1), ("u", 0, 0), ("u", 0, -1), ("u", 0, True), ("u", 0, 4),
        ]:
            try:
                limiter.allow(*args)
            except RateLimitError:
                continue
            raise AssertionError(f"{cls.__name__} accepted call {args}")
    return "config and argument validation"


def check_fixed_boundaries_denied_immutability_and_isolation():
    limiter = FixedWindowLimiter(4, 10)
    assert limiter.allow("a", 0, 2) == Decision(True, 2, 0, 10)
    assert limiter.allow("a", 9, 3) == Decision(False, 2, 1, 10)
    assert limiter.allow("a", 9, 2) == Decision(True, 0, 0, 10)
    assert limiter.allow("b", 9, 4) == Decision(True, 0, 0, 10)
    assert limiter.allow("a", 10, 4) == Decision(True, 0, 0, 20)
    assert limiter.allow("a", 19, 1) == Decision(False, 0, 1, 20)
    assert limiter.allow("a", 20, 1) == Decision(True, 3, 0, 30)
    return "fixed bucket boundaries and isolation"


def check_sliding_expiry_boundary_and_pruning():
    limiter = SlidingWindowLimiter(2, 10)
    assert limiter.allow("u", 0) == Decision(True, 1, 0, 10)
    assert limiter.allow("u", 5) == Decision(True, 0, 0, 10)
    assert limiter.allow("u", 9) == Decision(False, 0, 1, 10)
    assert limiter.allow("u", 10) == Decision(True, 0, 0, 15)
    assert limiter.allow("u", 15) == Decision(True, 0, 0, 20)
    assert limiter.allow("u", 19) == Decision(False, 0, 1, 20)
    assert limiter.allow("u", 20) == Decision(True, 0, 0, 25)
    return "sliding expiry at exact boundary"


def check_sliding_weighted_retry_timing():
    limiter = SlidingWindowLimiter(4, 10)
    assert limiter.allow("u", 0, 2).allowed
    assert limiter.allow("u", 3, 1).allowed
    assert limiter.allow("u", 4, 1).allowed
    decision = limiter.allow("u", 6, 2)
    assert decision == Decision(False, 0, 4, 10), decision
    decision = limiter.allow("u", 7, 3)
    assert decision == Decision(False, 0, 6, 13), decision
    assert limiter.allow("u", 10, 2) == Decision(True, 0, 0, 13)
    return "weighted retry timing"


def check_sliding_same_timestamp_and_conflicts():
    limiter = SlidingWindowLimiter(3, 5)
    assert limiter.allow("u", 2, 1) == Decision(True, 2, 0, 7)
    assert limiter.allow("u", 2, 2) == Decision(True, 0, 0, 7)
    assert limiter.allow("u", 2, 1) == Decision(False, 0, 5, 7)
    assert limiter.allow("u", 7, 3) == Decision(True, 0, 0, 12)
    return "same timestamp merge and conflicts"


def check_tiered_validation_isolation_and_parse_rate():
    for bad in [{}, {"free": (0, 60)}, {"free": (1, 0)}, {"": (1, 60)}, {"free": (1, 2, 3)}, {"free": True}, []]:
        try:
            TieredLimiter(bad)
        except RateLimitError:
            continue
        raise AssertionError(f"bad tier config accepted: {bad!r}")
    limiter = TieredLimiter({"free": (1, 5), "pro": (2, 10)})
    assert limiter.allow("free", "k", 0) == Decision(True, 0, 0, 5)
    assert limiter.allow("free", "k", 1) == Decision(False, 0, 4, 5)
    assert limiter.allow("pro", "k", 1) == Decision(True, 1, 0, 10)
    assert limiter.allow("pro", "k", 5) == Decision(True, 0, 0, 10)
    assert limiter.allow("free", "k", 5) == Decision(True, 0, 0, 10)
    try:
        limiter.allow("missing", "k", 0)
    except RateLimitError:
        pass
    else:
        raise AssertionError("unknown tier accepted")
    assert parse_rate("1/1") == (1, 1)
    assert parse_rate(" 007 / 60\n") == (7, 60)
    for bad in ["", "/", "1/", "/2", "0/1", "1/0", "-1/2", "1/2/3", "1.0/2", "a/b", 5, None]:
        try:
            parse_rate(bad)
        except RateLimitError:
            continue
        raise AssertionError(f"bad rate accepted: {bad!r}")
    return "tier config and parse_rate"


def check_token_bucket_refill_and_retry_fractions():
    limiter = TokenBucketLimiter(3, 2, 4, 0)
    assert limiter.allow("u", 0, 1) == Decision(False, 0, 2, 2)
    assert limiter.allow("u", 2, 1) == Decision(True, 0, 0, 8)
    assert limiter.allow("u", 3, 2) == Decision(False, 0, 3, 6)
    assert limiter.allow("u", 6, 2) == Decision(True, 0, 0, 12)
    assert limiter.allow("u", 6, 3) == Decision(False, 0, 6, 12)
    return "token bucket fractional refill and retry"


def check_token_bucket_validation_cap_and_independence():
    for args in [
        (0, 1, 1), (1, 0, 1), (1, 1, 0), (False, 1, 1), (1, False, 1), (1, 1, False),
        (2, 1, 1, 3), (2, 1, 1, -1), (2, 1, 1, True), (2.0, 1, 1),
    ]:
        try:
            TokenBucketLimiter(*args)
        except RateLimitError:
            continue
        raise AssertionError(f"bad token config accepted: {args}")
    limiter = TokenBucketLimiter(2, 1, 1)
    assert limiter.allow("a", 0, 2) == Decision(True, 0, 0, 2)
    assert limiter.allow("a", 10, 1) == Decision(True, 1, 0, 11)
    assert limiter.allow("b", 10, 1) == Decision(True, 1, 0, 11)
    try:
        limiter.allow("a", 9, 1)
    except RateLimitError:
        pass
    else:
        raise AssertionError("backwards time accepted")
    for args in [("", 0, 1), ("u", -1, 1), ("u", True, 1), ("u", 0, 3), ("u", 0, 0), ("u", 0, True)]:
        try:
            limiter.allow(*args)
        except RateLimitError:
            continue
        raise AssertionError(f"bad token call accepted: {args}")
    return "token bucket validation, cap, and backward time"
''',
    },
}

from .expansions import api_ratelimit_expansion as _expansion  # noqa: E402

REPO["extensions"] = [_expansion.EXTENSION]
