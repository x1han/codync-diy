"""Scenario 3 repository: gateway response transforms and middleware chain."""

REPO = {
    "name": "pipeline",
    "package": "pipeline",
    "task_id": "medium-api-pipeline",
    "title": "Fix header normalization, merge patch, pagination, ETags, and middleware chain",
    "objective": (
        "Fix the pipeline package. headers.canonicalize_headers accepts a dict or iterable of (name,value) "
        "pairs, validates RFC token header names (non-empty string) and string values without CR/LF, strips "
        "surrounding whitespace from values, lower-cases names, combines duplicate case-insensitive names by "
        "joining values with ', ' in input order, and returns a new dict without mutating input; invalid "
        "input raises PipelineError. headers.parse_cache_control(value) parses a Cache-Control string into "
        "dict with lower-cased directive names: 'name' yields True, 'name=value' yields value string, "
        "quoted values are unquoted with backslash escapes, commas inside quotes are preserved, duplicate "
        "directives use the last value, empty comma segments are ignored, surrounding whitespace is allowed, "
        "and malformed input (unterminated quote/escape, stray characters, non-str) raises PipelineError. "
        "transform.merge_patch(target, patch) implements JSON Merge Patch without mutating inputs: object "
        "patches merge recursively, null object members delete keys, non-object patches replace the target, "
        "lists are replaced atomically, and non-string dict keys raise PipelineError. transform.paginate("
        "items, page, per_page, max_per_page=100) validates items as list/tuple, page and per_page as "
        "non-bool integers >=1 with per_page <= max_per_page (max_per_page positive non-bool integer), and "
        "returns {items, page, per_page, total, total_pages, has_next, has_prev} where total_pages is 0 for "
        "empty items else ceil(total/per_page), has_next = page < total_pages, has_prev = page > 1 and "
        "total_pages > 0; slicing beyond the end returns an empty items list. etag.compute_etag(payload, "
        "weak=False) hashes bytes directly, encodes str as UTF-8, or canonical JSON (sorted keys, compact "
        "separators, ensure_ascii=False) with SHA-256 hex and returns quoted tag or W/\"...\" for weak. "
        "etag.if_none_match(header_value, etag) validates etag as quoted or W/\"...\" tag, returns False "
        "for None/whitespace-only header, True if any comma-separated entity-tag weakly matches (W/ ignored "
        "on either side) or if a token is '*', and raises PipelineError for malformed headers/tags; commas "
        "inside quoted tags are part of the tag. chain.run_chain(context, middlewares, terminal) validates "
        "middlewares as callables and terminal callable, calls middleware(context, next_fn) in order where "
        "next_fn invokes the remainder of the chain, propagates return values, supports short-circuiting "
        "when next_fn is not called, and raises PipelineError for invalid configuration. "
        "Do not modify any file under tests/."
    ),
    "files": {
        ".gitignore": r'''
__pycache__/
*.pyc
.pytest_cache/
''',
        "README.md": r'''
# pipeline

Gateway helpers: header canonicalization, Cache-Control parsing, JSON merge patch, pagination,
ETag conditional matching, and middleware chaining.

Acceptance command: `python3 -m unittest discover -s tests`
''',
        "pipeline/__init__.py": r'''
from .chain import run_chain
from .etag import compute_etag, if_none_match
from .headers import canonicalize_headers, parse_cache_control
from .models import PipelineError
from .transform import merge_patch, paginate

__all__ = [
    "PipelineError",
    "canonicalize_headers",
    "compute_etag",
    "if_none_match",
    "merge_patch",
    "paginate",
    "parse_cache_control",
    "run_chain",
]
''',
        "pipeline/models.py": r'''
"""Pipeline models."""

from __future__ import annotations


class PipelineError(ValueError):
    """Raised when gateway input or configuration is invalid."""
''',
        "pipeline/headers.py": r'''
"""Header helpers."""

from __future__ import annotations

from .models import PipelineError


def canonicalize_headers(headers):
    if isinstance(headers, dict):
        items = list(headers.items())
    else:
        items = list(headers)
    result = {}
    for name, value in items:
        result[str(name).lower()] = str(value)
    return result


def parse_cache_control(value):
    if not isinstance(value, str):
        raise PipelineError("cache-control must be a string")
    result = {}
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            key, val = part.split("=", 1)
            result[key.strip().lower()] = val.strip().strip('"')
        else:
            result[part.lower()] = True
    return result
''',
        "pipeline/transform.py": r'''
"""JSON transforms and pagination."""

from __future__ import annotations

import copy

from .models import PipelineError


def merge_patch(target, patch):
    if isinstance(patch, dict):
        if not isinstance(target, dict):
            target = {}
        for key, value in patch.items():
            if value is None:
                target.pop(key, None)
            else:
                target[key] = merge_patch(target.get(key), value)
        return target
    return patch


def paginate(items, page, per_page, max_per_page=100):
    if page < 1:
        raise PipelineError("page must be >= 1")
    if per_page < 1 or per_page > max_per_page:
        raise PipelineError("per_page out of range")
    total = len(items)
    total_pages = total // per_page
    start = (page - 1) * per_page
    return {
        "items": list(items[start : start + per_page]),
        "page": page,
        "per_page": per_page,
        "total": total,
        "total_pages": total_pages,
    }
''',
        "pipeline/etag.py": r'''
"""ETag helpers."""

from __future__ import annotations

import hashlib
import json

from .models import PipelineError


def compute_etag(payload, weak=False):
    if isinstance(payload, (bytes, bytearray)):
        data = bytes(payload)
    elif isinstance(payload, str):
        data = payload.encode("utf-8")
    else:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    prefix = "W/" if weak else ""
    return f'{prefix}"{digest}"'


def if_none_match(header_value, etag):
    if header_value is None:
        return False
    return header_value.strip() == etag
''',
        "pipeline/chain.py": r'''
"""Middleware chain runner."""

from __future__ import annotations

from .models import PipelineError


def run_chain(context, middlewares, terminal):
    if not callable(terminal):
        raise PipelineError("terminal must be callable")
    items = list(middlewares)
    result = terminal(context)
    for middleware in reversed(items):
        result = middleware(context, lambda value=result: value)
    return result
''',
        "tests/test_pipeline.py": r'''
import hashlib
import json
import unittest

from pipeline import (
    PipelineError,
    canonicalize_headers,
    compute_etag,
    if_none_match,
    merge_patch,
    paginate,
    parse_cache_control,
    run_chain,
)


class HeaderTests(unittest.TestCase):
    def test_canonicalize_headers_dict_and_pairs(self):
        original = {"Content-Type": " application/json ", "X-Trace": "a", "x-trace": "b"}
        result = canonicalize_headers(original)
        self.assertEqual(
            result, {"content-type": "application/json", "x-trace": "a, b"}
        )
        self.assertEqual(original["X-Trace"], "a")
        self.assertEqual(
            canonicalize_headers([("X-A", "1"), ("x-a", " 2 ")]),
            {"x-a": "1, 2"},
        )
        for bad in [
            {"Bad Name": "1"},
            {"X:Y": "1"},
            {"": "1"},
            {"X-A": "a\r\nb"},
            {"X-A": 5},
            {"X-A": None},
        ]:
            with self.assertRaises(PipelineError):
                canonicalize_headers(bad)

    def test_parse_cache_control_flags_quotes_and_duplicates(self):
        self.assertEqual(
            parse_cache_control(
                'max-age=60, no-cache, private="Set-Cookie, X", foo="a\\"b", max-age=30'
            ),
            {
                "max-age": "30",
                "no-cache": True,
                "private": "Set-Cookie, X",
                "foo": 'a"b',
            },
        )
        self.assertEqual(parse_cache_control(" , no-store , "), {"no-store": True})
        self.assertEqual(parse_cache_control("x=, y=ok"), {"x": "", "y": "ok"})
        self.assertEqual(parse_cache_control(""), {})
        for bad in ['a="unterminated', 'a="x\\', "a b", 5]:
            with self.assertRaises(PipelineError):
                parse_cache_control(bad)

    def test_canonicalize_headers_pairs_empty_and_container_errors(self):
        self.assertEqual(canonicalize_headers([("X-A", "")]), {"x-a": ""})
        self.assertEqual(canonicalize_headers({"X-A": "\t v \t"}), {"x-a": "v"})
        with self.assertRaises(PipelineError):
            canonicalize_headers([("only", "one", "extra")])
        with self.assertRaises(PipelineError):
            canonicalize_headers(None)

    def test_parse_cache_control_case_whitespace_and_escaped_comma(self):
        self.assertEqual(
            parse_cache_control('Public , MAX-AGE=10, x="a\\"b,c"'),
            {"public": True, "max-age": "10", "x": 'a"b,c'},
        )
        self.assertEqual(parse_cache_control("a=1, a=2"), {"a": "2"})


class TransformTests(unittest.TestCase):
    def test_merge_patch_nested_nulls_lists_and_immutability(self):
        target = {"a": 1, "b": {"x": 1, "y": 2}, "c": [1, 2], "keep": True}
        patch = {
            "b": {"y": None, "z": 3},
            "c": [3],
            "d": None,
            "e": {"k": 1},
        }
        before_target = json.dumps(target, sort_keys=True)
        before_patch = json.dumps(patch, sort_keys=True)
        result = merge_patch(target, patch)
        self.assertEqual(
            result,
            {
                "a": 1,
                "b": {"x": 1, "z": 3},
                "c": [3],
                "keep": True,
                "e": {"k": 1},
            },
        )
        self.assertEqual(json.dumps(target, sort_keys=True), before_target)
        self.assertEqual(json.dumps(patch, sort_keys=True), before_patch)
        self.assertEqual(merge_patch([1, 2], [3]), [3])
        self.assertEqual(merge_patch({"a": 1}, {"a": {"b": 2}}), {"a": {"b": 2}})
        self.assertEqual(merge_patch(5, {"a": 1}), {"a": 1})
        self.assertIsNone(merge_patch({"a": 1}, None))

    def test_merge_patch_validation(self):
        patch = {"ok": 1}
        with self.assertRaises(PipelineError):
            merge_patch({"a": 1}, {1: "bad"})
        self.assertEqual(patch, {"ok": 1})

    def test_merge_patch_root_and_list_replacement(self):
        self.assertEqual(merge_patch({"a": [1, 2]}, {"a": [3]}), {"a": [3]})
        self.assertEqual(merge_patch([1], {"a": 1}), {"a": 1})
        self.assertEqual(merge_patch({"a": 1}, "text"), "text")
        self.assertEqual(merge_patch({"a": 1}, {"b": None}), {"a": 1})
        self.assertEqual(merge_patch({"a": {"b": 1}}, {"a": None}), {})

    def test_paginate_edges_and_flags(self):
        items = list(range(25))
        self.assertEqual(
            paginate(items, 3, 10),
            {
                "items": [20, 21, 22, 23, 24],
                "page": 3,
                "per_page": 10,
                "total": 25,
                "total_pages": 3,
                "has_next": False,
                "has_prev": True,
            },
        )
        first = paginate(items, 1, 10)
        self.assertEqual(first["items"], list(range(10)))
        self.assertTrue(first["has_next"])
        self.assertFalse(first["has_prev"])
        beyond = paginate(items, 4, 10)
        self.assertEqual(beyond["items"], [])
        self.assertFalse(beyond["has_next"])
        empty = paginate([], 1, 10)
        self.assertEqual(
            empty,
            {
                "items": [],
                "page": 1,
                "per_page": 10,
                "total": 0,
                "total_pages": 0,
                "has_next": False,
                "has_prev": False,
            },
        )

    def test_paginate_validation(self):
        for args in [
            (list(range(5)), 0, 10),
            (list(range(5)), True, 10),
            (list(range(5)), 1, 0),
            (list(range(5)), 1, 101),
            (list(range(5)), 1, True),
            ("abc", 1, 10),
        ]:
            with self.assertRaises(PipelineError):
                paginate(*args)
        with self.assertRaises(PipelineError):
            paginate([1], 1, 5, max_per_page=4)
        with self.assertRaises(PipelineError):
            paginate([1], 1, 5, max_per_page=0)

    def test_paginate_tuple_and_single_page(self):
        result = paginate((1, 2, 3), 1, 3)
        self.assertEqual(result["items"], [1, 2, 3])
        self.assertEqual(result["total_pages"], 1)
        self.assertFalse(result["has_next"])
        self.assertFalse(result["has_prev"])
        self.assertEqual(paginate([1, 2, 3], 2, 2)["items"], [3])
        with self.assertRaises(PipelineError):
            paginate((1,), 1, 1, max_per_page=True)


class EtagTests(unittest.TestCase):
    def test_compute_etag_canonical_and_weak(self):
        digest = hashlib.sha256(b'{"a":2,"b":1}').hexdigest()
        self.assertEqual(compute_etag({"b": 1, "a": 2}), f'"{digest}"')
        self.assertEqual(
            compute_etag({"a": 2, "b": 1}, weak=True), f'W/"{digest}"'
        )
        self.assertEqual(compute_etag(b"abc"), '"' + hashlib.sha256(b"abc").hexdigest() + '"')
        self.assertEqual(compute_etag("abc"), compute_etag(b"abc"))

    def test_if_none_match_weak_wildcard_list_and_malformed(self):
        etag = compute_etag({"a": 1})
        weak = compute_etag({"a": 1}, weak=True)
        self.assertTrue(if_none_match(etag, etag))
        self.assertTrue(if_none_match(weak, etag))
        self.assertTrue(if_none_match(etag, weak))
        self.assertTrue(if_none_match(f'"other", {etag}', etag))
        self.assertTrue(if_none_match("*", etag))
        self.assertFalse(if_none_match('"other"', etag))
        self.assertFalse(if_none_match(None, etag))
        self.assertFalse(if_none_match("   ", etag))
        for bad_header in ['"unterminated', "bare-token", '"a"b"']:
            with self.assertRaises(PipelineError):
                if_none_match(bad_header, etag)
        with self.assertRaises(PipelineError):
            if_none_match(etag, "not-an-etag")
        self.assertTrue(if_none_match('"a,b"', '"a,b"'))

    def test_compute_etag_unicode_and_invalid_payload(self):
        expected = (
            '"' + hashlib.sha256('{"k":"é"}'.encode("utf-8")).hexdigest() + '"'
        )
        self.assertEqual(compute_etag({"k": "é"}), expected)
        with self.assertRaises(PipelineError):
            compute_etag(object())

    def test_if_none_match_non_string_and_empty_tokens(self):
        etag = compute_etag({"a": 1})
        with self.assertRaises(PipelineError):
            if_none_match(123, etag)
        self.assertFalse(if_none_match("", etag))
        self.assertTrue(if_none_match('"x",, "y", ' + etag, etag))


class ChainTests(unittest.TestCase):
    def test_chain_order_short_circuit_and_validation(self):
        log = []
        context = {"log": log}

        def first(ctx, nxt):
            ctx["log"].append("first-before")
            result = nxt()
            ctx["log"].append("first-after")
            return result

        def second(ctx, nxt):
            ctx["log"].append("second-before")
            result = nxt()
            ctx["log"].append("second-after")
            return result

        def terminal(ctx):
            ctx["log"].append("terminal")
            return "ok"

        self.assertEqual(run_chain(context, [first, second], terminal), "ok")
        self.assertEqual(
            log,
            [
                "first-before",
                "second-before",
                "terminal",
                "second-after",
                "first-after",
            ],
        )

        halted_log = []

        def halt(ctx, nxt):
            halted_log.append("halt")
            return "stopped"

        def should_not_run(ctx, nxt):
            halted_log.append("inner")
            return nxt()

        self.assertEqual(
            run_chain({"log": halted_log}, [halt, should_not_run], terminal),
            "stopped",
        )
        self.assertEqual(halted_log, ["halt"])
        with self.assertRaises(PipelineError):
            run_chain({}, [first, "not-callable"], terminal)
        with self.assertRaises(PipelineError):
            run_chain({}, [], "not-callable")

    def test_chain_context_passthrough_and_invalid_middlewares(self):
        calls = []

        def middleware(ctx, nxt):
            calls.append("mw")
            return nxt()

        def term(ctx):
            calls.append("term")
            return 42

        self.assertEqual(run_chain(None, [middleware], term), 42)
        self.assertEqual(calls, ["mw", "term"])
        with self.assertRaises(PipelineError):
            run_chain({}, None, lambda ctx: 1)


if __name__ == "__main__":
    unittest.main()
''',
    },
    "reference_files": {
        "pipeline/headers.py": r'''
"""Header helpers."""

from __future__ import annotations

import re

from .models import PipelineError

_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_TOKEN_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def canonicalize_headers(headers):
    if isinstance(headers, dict):
        items = list(headers.items())
    else:
        try:
            items = list(headers)
        except TypeError as exc:
            raise PipelineError("headers must be a mapping or iterable of pairs") from exc
    if not isinstance(headers, dict):
        for item in items:
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                raise PipelineError("header pairs must be (name, value)")
    result = {}
    for name, value in items:
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise PipelineError(f"invalid header name: {name!r}")
        if not isinstance(value, str):
            raise PipelineError(f"invalid header value for {name}")
        if "\r" in value or "\n" in value:
            raise PipelineError("header value cannot contain CR/LF")
        cleaned = value.strip(" \t")
        key = name.lower()
        if key in result:
            result[key] = f"{result[key]}, {cleaned}"
        else:
            result[key] = cleaned
    return result


def parse_cache_control(value):
    if not isinstance(value, str):
        raise PipelineError("cache-control must be a string")
    result = {}
    index = 0
    length = len(value)
    while index < length:
        while index < length and value[index] in " \t,":
            index += 1
        if index >= length:
            break
        start = index
        while index < length and value[index] not in " \t=,":
            if value[index] == '"' or value[index] in "\r\n":
                raise PipelineError("invalid cache-control directive name")
            index += 1
        key = value[start:index].strip().lower()
        if not key or not _TOKEN_RE.match(key):
            raise PipelineError("invalid cache-control directive name")
        while index < length and value[index] in " \t":
            index += 1
        if index < length and value[index] == "=":
            index += 1
            while index < length and value[index] in " \t":
                index += 1
            if index < length and value[index] == '"':
                index += 1
                chars = []
                closed = False
                while index < length:
                    ch = value[index]
                    if ch == "\\":
                        index += 1
                        if index >= length:
                            raise PipelineError("unterminated escape")
                        chars.append(value[index])
                        index += 1
                    elif ch == '"':
                        index += 1
                        closed = True
                        break
                    else:
                        if ch in "\r\n":
                            raise PipelineError("invalid quoted value")
                        chars.append(ch)
                        index += 1
                if not closed:
                    raise PipelineError("unterminated quoted value")
                directive_value = "".join(chars)
            else:
                start = index
                while index < length and value[index] not in ", \t":
                    if value[index] in "\r\n\"":
                        raise PipelineError("invalid directive value")
                    index += 1
                directive_value = value[start:index]
            result[key] = directive_value
            while index < length and value[index] in " \t":
                index += 1
            if index < length and value[index] != ",":
                raise PipelineError("malformed cache-control directive")
        else:
            result[key] = True
            if index < length and value[index] != ",":
                raise PipelineError("malformed cache-control directive")
        if index < length and value[index] == ",":
            index += 1
    return result
''',
        "pipeline/transform.py": r'''
"""JSON transforms and pagination."""

from __future__ import annotations

import copy

from .models import PipelineError


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_patch_keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise PipelineError("patch object keys must be strings")
            _validate_patch_keys(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _validate_patch_keys(item)


def merge_patch(target, patch):
    _validate_patch_keys(patch)
    if isinstance(patch, dict):
        result = copy.deepcopy(target) if isinstance(target, dict) else {}
        for key, value in patch.items():
            if value is None:
                result.pop(key, None)
            else:
                if key in result:
                    current = result[key]
                else:
                    current = None
                result[key] = merge_patch(current, value)
        return result
    return copy.deepcopy(patch)


def paginate(items, page, per_page, max_per_page=100):
    if not isinstance(items, (list, tuple)):
        raise PipelineError("items must be a list or tuple")
    if not _is_int(page) or page < 1:
        raise PipelineError("page must be a positive integer")
    if not _is_int(max_per_page) or max_per_page < 1:
        raise PipelineError("max_per_page must be a positive integer")
    if not _is_int(per_page) or per_page < 1 or per_page > max_per_page:
        raise PipelineError("per_page out of range")
    total = len(items)
    total_pages = 0 if total == 0 else (total + per_page - 1) // per_page
    start = (page - 1) * per_page
    page_items = list(items[start : start + per_page])
    return {
        "items": page_items,
        "page": page,
        "per_page": per_page,
        "total": total,
        "total_pages": total_pages,
        "has_next": page < total_pages,
        "has_prev": page > 1 and total_pages > 0,
    }
''',
        "pipeline/etag.py": r'''
"""ETag helpers."""

from __future__ import annotations

import hashlib
import json
import re

from .models import PipelineError

_ETAG_RE = re.compile(r'^(W/)?"[^"\r\n]*"$')


def compute_etag(payload, weak=False):
    if isinstance(payload, (bytes, bytearray)):
        data = bytes(payload)
    elif isinstance(payload, str):
        data = payload.encode("utf-8")
    else:
        try:
            data = json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise PipelineError(f"cannot serialize payload for ETag: {exc}") from exc
    digest = hashlib.sha256(data).hexdigest()
    prefix = "W/" if weak else ""
    return f'{prefix}"{digest}"'


def _validate_etag(tag):
    if not isinstance(tag, str) or not _ETAG_RE.match(tag):
        raise PipelineError(f"invalid ETag: {tag!r}")


def _opaque(tag):
    return tag[2:] if tag.startswith("W/") else tag


def _split_entity_tags(header_value):
    tokens = []
    current = []
    in_quotes = False
    for ch in header_value:
        if ch == '"':
            in_quotes = not in_quotes
            current.append(ch)
        elif ch == "," and not in_quotes:
            token = "".join(current).strip()
            if token:
                tokens.append(token)
            current = []
        else:
            if ch in "\r\n":
                raise PipelineError("invalid ETag header")
            current.append(ch)
    if in_quotes:
        raise PipelineError("unterminated quote in ETag header")
    token = "".join(current).strip()
    if token:
        tokens.append(token)
    return tokens


def if_none_match(header_value, etag):
    _validate_etag(etag)
    if header_value is None:
        return False
    if not isinstance(header_value, str):
        raise PipelineError("If-None-Match must be a string")
    if not header_value.strip():
        return False
    tokens = _split_entity_tags(header_value)
    target = _opaque(etag)
    for token in tokens:
        if token == "*":
            return True
        _validate_etag(token)
        if _opaque(token) == target:
            return True
    return False
''',
        "pipeline/chain.py": r'''
"""Middleware chain runner."""

from __future__ import annotations

from .models import PipelineError


def run_chain(context, middlewares, terminal):
    if not callable(terminal):
        raise PipelineError("terminal must be callable")
    try:
        items = list(middlewares)
    except TypeError as exc:
        raise PipelineError("middlewares must be iterable") from exc
    for middleware in items:
        if not callable(middleware):
            raise PipelineError("middleware must be callable")

    def dispatch(index):
        if index >= len(items):
            return terminal(context)

        def next_fn():
            return dispatch(index + 1)

        return items[index](context, next_fn)

    return dispatch(0)
''',
    },
    "hidden_checks": {
        "pipeline_hidden.py": r'''
import hashlib

from pipeline import (
    PipelineError,
    canonicalize_headers,
    compute_etag,
    if_none_match,
    merge_patch,
    paginate,
    parse_cache_control,
    run_chain,
)


def check_headers_injection_duplicates_and_pairs():
    assert canonicalize_headers({}) == {}
    assert canonicalize_headers([("X-A", " 1 "), ("x-a", "2"), ("X-B", "")]) == {
        "x-a": "1, 2",
        "x-b": "",
    }
    for bad in [
        {"X-A": "a\nb"},
        {"X A": "1"},
        {"X\tA": "1"},
        {"X-A": b"bytes"},
        [("only-one",)],
        [(1, "x")],
        None,
    ]:
        try:
            canonicalize_headers(bad)
        except PipelineError:
            continue
        raise AssertionError(f"expected header error for {bad!r}")
    return "header validation and combining"


def check_cache_control_parser_edges():
    assert parse_cache_control('public, max-age=" 60 ", x="a\\,b"') == {
        "public": True,
        "max-age": " 60 ",
        "x": "a,b",
    }
    assert parse_cache_control("a=1,a=2,b") == {"a": "2", "b": True}
    assert parse_cache_control("foo=") == {"foo": ""}
    for bad in ['a="x', 'a="x\\', "a=1 b=2", "a=1, =2", "a\t=1, \"q\"", "\r\n", None]:
        try:
            parse_cache_control(bad)
        except PipelineError:
            continue
        raise AssertionError(f"expected cache-control error for {bad!r}")
    return "cache-control quoted values and errors"


def check_merge_patch_deepcopy_and_validation():
    target = {"a": {"b": [1, {"c": 2}]}, "d": None}
    result = merge_patch(target, {"a": {"b": None, "e": {"f": 1}}, "g": [1]})
    assert result == {"a": {"e": {"f": 1}}, "d": None, "g": [1]}, result
    assert target == {"a": {"b": [1, {"c": 2}]}, "d": None}
    first = merge_patch(target, {"a": {"b": None}})
    first["a"]["x"] = 1
    assert "x" not in target["a"]
    assert merge_patch({"a": 1}, {"a": None}) == {}
    assert merge_patch({"a": 1}, {"a": [1, 2]}) == {"a": [1, 2]}
    assert merge_patch(None, {"x": None}) == {}
    for bad in [{1: "x"}, {"a": {2: "y"}}, {"a": [{3: "z"}]}]:
        try:
            merge_patch({"k": 1}, bad)
        except PipelineError:
            continue
        raise AssertionError(f"expected merge error for {bad!r}")
    return "merge patch deep copy and nested validation"


def check_paginate_bounds_and_types():
    items = list(range(10))
    page = paginate(items, 2, 5, max_per_page=5)
    assert page == {
        "items": [5, 6, 7, 8, 9],
        "page": 2,
        "per_page": 5,
        "total": 10,
        "total_pages": 2,
        "has_next": False,
        "has_prev": True,
    }, page
    beyond = paginate((1, 2, 3), 5, 2, max_per_page=2)
    assert beyond["items"] == [] and beyond["total_pages"] == 2
    assert beyond["has_next"] is False and beyond["has_prev"] is True
    one = paginate([1], 1, 1, max_per_page=1)
    assert one["total_pages"] == 1 and one["has_next"] is False and one["has_prev"] is False
    for args in [
        ([1], 1, 2, 1),
        ([1], 1, 2, True),
        ([1], True, 2),
        ([1], 1, True),
        ([1], 1.0, 2),
        ([1], 1, 2.0),
        (None, 1, 2),
    ]:
        try:
            paginate(args[0], args[1], args[2], *args[3:])
        except PipelineError:
            continue
        raise AssertionError(f"expected paginate error for {args}")
    return "pagination bounds and types"


def check_etag_canonical_weak_and_conditional():
    expected = '"' + hashlib.sha256('{"a":"café","b":[1,2]}'.encode("utf-8")).hexdigest() + '"'
    tag = compute_etag({"b": [1, 2], "a": "café"})
    assert tag == expected, tag
    weak = compute_etag({"b": [1, 2], "a": "café"}, weak=True)
    assert weak == "W/" + expected
    assert compute_etag({"x": 1}) != compute_etag({"x": 2})
    assert if_none_match(f'W/"x", {tag}, "z"', weak) is True
    assert if_none_match(f' "x",{tag} ', tag) is True
    assert if_none_match('"x", "y"', tag) is False
    assert if_none_match("*, \"x\"", tag) is True
    assert if_none_match('"a,b"', '"a,b"') is True
    assert if_none_match('W/"a,b"', '"a,b"') is True
    for header in ['"a', 'w/"abc"', '""x""', "a,b", '"a" "b"']:
        try:
            if_none_match(header, tag)
        except PipelineError:
            continue
        raise AssertionError(f"expected header error for {header!r}")
    for bad_etag in ["abc", 'w/"abc"', '"a\nb"', None]:
        try:
            if_none_match("*", bad_etag)
        except PipelineError:
            continue
        raise AssertionError(f"expected etag error for {bad_etag!r}")
    return "ETag canonical, weak, wildcard parsing"


def check_chain_order_short_circuit_and_errors():
    trace = []

    def make(name, stop=False):
        def middleware(ctx, nxt):
            trace.append(name + "-in")
            if stop:
                return name + "-stop"
            value = nxt()
            trace.append(name + "-out")
            return value
        return middleware

    result = run_chain(
        {"k": 1},
        [make("a"), make("b")],
        lambda ctx: trace.append("term") or ctx["k"],
    )
    assert result == 1
    assert trace == ["a-in", "b-in", "term", "b-out", "a-out"], trace
    trace.clear()
    result = run_chain({}, [make("a"), make("b", stop=True), make("c")], lambda ctx: "term")
    assert result == "b-stop"
    assert trace == ["a-in", "b-in", "a-out"], trace
    for args in [({}, [lambda c, n: n(), 5], lambda c: 1), ({}, [lambda c, n: n()], None), ({}, 5, lambda c: 1)]:
        try:
            run_chain(*args)
        except PipelineError:
            continue
        raise AssertionError(f"expected chain error for {args}")
    return "chain order, short circuit, validation"


def check_headers_iterable_and_wildcard_hidden_edges():
    assert canonicalize_headers(iter([("X-A", " 1 "), ("x-a", "2")])) == {
        "x-a": "1, 2"
    }
    assert canonicalize_headers({"X-A": "\t a \t", "X-B": ""}) == {
        "x-a": "a",
        "x-b": "",
    }
    for bad in [
        [("a", "1", "extra")],
        [("a",)],
        "not-pairs",
        {"X-A": "x\ny"},
        {"X-A": "a\rb"},
        {"X-A": []},
    ]:
        try:
            canonicalize_headers(bad)
        except PipelineError:
            continue
        raise AssertionError(f"expected header error for {bad!r}")
    return "iterable header pairs and control chars"


def check_etag_more_weak_and_header_edges():
    assert if_none_match('W/"abc", "def"', 'W/"def"') is True
    assert if_none_match('"abc", W/"def"', '"def"') is True
    assert if_none_match('", ,"', '"def"') is False
    assert if_none_match('""', '""') is True
    assert if_none_match('W/"a"', '"a"') is True
    assert if_none_match('"a"', 'W/"a"') is True
    for header in ['W/"abc', 'W/"a"b"', "W/", ",,"]:
        if header == ",,":
            assert if_none_match(header, '"a"') is False
            continue
        try:
            if_none_match(header, '"a"')
        except PipelineError:
            continue
        raise AssertionError(f"expected header error for {header!r}")
    for bad_etag in ['"a" "b"', 'W/abc', ""]:
        try:
            if_none_match("*", bad_etag)
        except PipelineError:
            continue
        raise AssertionError(f"expected etag error for {bad_etag!r}")
    return "weak comparisons and malformed tags"
''',
    },
}

from .expansions import api_pipeline_expansion as _expansion  # noqa: E402

REPO["extensions"] = [_expansion.EXTENSION]
