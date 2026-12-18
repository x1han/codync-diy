"""Scenario 3 repository: route pattern matching and query parsing."""

REPO = {
    "name": "routing",
    "package": "routing",
    "task_id": "medium-api-routing",
    "title": "Fix route pattern matching, precedence, query parsing, and dispatch",
    "objective": (
        "Fix the routing package. Route patterns must start with '/', must not contain '?' or '#', and "
        "(except for root '/') must not contain empty or trailing segments; static segments cannot contain "
        "'*' or braces. Parameter segments are exactly {name} (matches one non-empty segment) or {name:int} "
        "(matches an ASCII digit segment and yields int(value)); a final segment *name matches zero or more "
        "remaining segments and captures their decoded values joined by '/' (empty string when none). "
        "Parameter/wildcard names must be valid identifiers and unique within a pattern; wildcards are only "
        "allowed as the final segment; invalid patterns raise RoutingError. Paths must be strings starting "
        "with '/', with no '?' or '#'; each segment is percent-decoded (UTF-8) before matching; empty "
        "segments do not match static/param/int segments; root '/' has zero segments. Precedence among "
        "matching patterns is lexicographic by segment rank with static > int > param > wildcard, preferring "
        "a pattern that ends over one continuing with a wildcard (e.g. '/a' beats '/a/*rest'), and ties are "
        "broken by earlier declaration order. Router.add validates a Route (non-empty method normalized to "
        "uppercase, non-empty unique name, valid pattern, unique method+pattern) atomically. "
        "Router.resolve(method, path) returns {'status': 200, 'route': route.name, 'params': params} for "
        "the best matching route for the normalized method; if the path matches routes for other methods it "
        "returns {'status': 405, 'route': None, 'params': {}, 'allowed_methods': sorted_methods}; otherwise "
        "404 with the same keys and empty allowed_methods. HEAD falls back to the best GET route when no "
        "explicit HEAD route matches; allowed_methods includes 'HEAD' whenever 'GET' is allowed. "
        "query.parse_query strips an optional leading '?', splits on '&', ignores empty segments, splits "
        "each part on the first '=' (missing '=' means empty value), decodes percent escapes and '+' as "
        "space, and returns dict key -> list of values in order; non-string query raises RoutingError. "
        "query.build_query(params) validates a dict of string keys to string or sequence-of-string values, "
        "emits sorted keys in input value order, percent-encodes with quote_plus, joins with '&', and "
        "returns '' for an empty dict. Do not modify any file under tests/."
    ),
    "files": {
        ".gitignore": r'''
__pycache__/
*.pyc
.pytest_cache/
''',
        "README.md": r'''
# routing

URL route pattern matching with deterministic precedence and query helpers.

Acceptance command: `python3 -m unittest discover -s tests`
''',
        "routing/__init__.py": r'''
from .models import Route, RoutingError
from .patterns import (
    RANK_STATIC,
    RANK_INT,
    RANK_PARAM,
    RANK_WILDCARD,
    match_pattern,
    pattern_specificity,
    split_path,
    validate_pattern,
)
from .query import build_query, parse_query
from .router import Router

__all__ = [
    "RANK_INT",
    "RANK_PARAM",
    "RANK_STATIC",
    "RANK_WILDCARD",
    "Route",
    "Router",
    "RoutingError",
    "build_query",
    "match_pattern",
    "parse_query",
    "pattern_specificity",
    "split_path",
    "validate_pattern",
]
''',
        "routing/models.py": r'''
"""Routing models."""

from __future__ import annotations

from dataclasses import dataclass


class RoutingError(ValueError):
    """Raised when a route, pattern, path, or query is invalid."""


@dataclass(frozen=True)
class Route:
    method: str
    pattern: str
    name: str
''',
        "routing/patterns.py": r'''
"""Pattern validation and matching."""

from __future__ import annotations

import re
import urllib.parse

from .models import RoutingError

RANK_WILDCARD = 0
RANK_PARAM = 1
RANK_INT = 2
RANK_STATIC = 3

_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def validate_pattern(pattern):
    if not isinstance(pattern, str) or not pattern.startswith("/"):
        raise RoutingError("pattern must start with /")
    if pattern == "/":
        return []
    if "?" in pattern or "#" in pattern:
        raise RoutingError("pattern cannot contain query or fragment")
    segments = pattern[1:].split("/")
    tokens = []
    for segment in segments:
        if segment == "":
            raise RoutingError("empty pattern segment")
        if segment.startswith("{"):
            name = segment.strip("{}")
            tokens.append(("param", name))
        elif segment.startswith("*"):
            if segment != segments[-1]:
                raise RoutingError("wildcard must be final")
            tokens.append(("wildcard", segment[1:]))
        else:
            tokens.append(("static", segment))
    return tokens


def split_path(path):
    if not isinstance(path, str) or not path.startswith("/"):
        raise RoutingError("path must start with /")
    if path == "/":
        return []
    return path[1:].split("/")


def match_pattern(pattern, path):
    tokens = validate_pattern(pattern)
    segments = split_path(path)
    params = {}
    index = 0
    for kind, value in tokens:
        if kind == "wildcard":
            params[value] = "/".join(segments[index:])
            return params
        if index >= len(segments):
            return None
        segment = segments[index]
        index += 1
        if kind == "static":
            if segment != value:
                return None
        elif kind == "param":
            params[value] = segment
        else:
            if not segment.isdigit():
                return None
            params[value] = int(segment)
    if index != len(segments):
        return None
    return params


def pattern_specificity(pattern):
    tokens = validate_pattern(pattern)
    ranks = {"static": RANK_STATIC, "int": RANK_INT, "param": RANK_PARAM, "wildcard": RANK_WILDCARD}
    return tuple(ranks[kind] for kind, _ in tokens)
''',
        "routing/query.py": r'''
"""Query string helpers."""

from __future__ import annotations

from .models import RoutingError


def parse_query(query):
    if query is None:
        return {}
    if not isinstance(query, str):
        raise RoutingError("query must be a string")
    if query.startswith("?"):
        query = query[1:]
    if not query:
        return {}
    result = {}
    for part in query.split("&"):
        if not part:
            continue
        if "=" in part:
            key, value = part.split("=", 1)
        else:
            key, value = part, ""
        result.setdefault(key, []).append(value)
    return result


def build_query(params):
    if not isinstance(params, dict):
        raise RoutingError("params must be a dict")
    parts = []
    for key, value in params.items():
        values = value if isinstance(value, (list, tuple)) else [value]
        for item in values:
            parts.append(f"{key}={item}")
    return "&".join(parts)
''',
        "routing/router.py": r'''
"""Route registry and dispatch."""

from __future__ import annotations

from .models import Route, RoutingError
from .patterns import match_pattern, pattern_specificity
from .query import parse_query


class Router:
    def __init__(self):
        self._routes = []

    def routes(self):
        return list(self._routes)

    def add(self, route):
        if not isinstance(route, Route):
            raise RoutingError("expected Route")
        self._routes.append(route)
        return route

    def resolve(self, method, path):
        matches = []
        for index, route in enumerate(self._routes):
            params = match_pattern(route.pattern, path)
            if params is not None and route.method == method:
                matches.append((index, route, params))
        if not matches:
            return {"status": 404, "route": None, "params": {}, "allowed_methods": []}
        index, route, params = matches[0]
        return {"status": 200, "route": route.name, "params": params}
''',
        "tests/test_routing.py": r'''
import unittest

from routing import (
    RANK_INT,
    RANK_PARAM,
    RANK_STATIC,
    RANK_WILDCARD,
    Route,
    Router,
    RoutingError,
    build_query,
    match_pattern,
    parse_query,
    pattern_specificity,
    split_path,
    validate_pattern,
)


class PatternTests(unittest.TestCase):
    def test_validate_pattern_accepts_and_rejects(self):
        validate_pattern("/")
        validate_pattern("/api/users/{id}")
        validate_pattern("/api/users/{id:int}")
        validate_pattern("/files/*rest")
        self.assertEqual(len(validate_pattern("/api/users/{id}")), 3)
        bad = [
            "",
            "api",
            "/a/",
            "/a//b",
            "/a/{id}/{id}",
            "/a/{id}/{id:int}",
            "/a/*rest/more",
            "/a/{bad-name}",
            "/a/{1bad}",
            "/a/*",
            "/a/x*y",
            "/a?x=1",
            "/a#frag",
        ]
        for pattern in bad:
            with self.assertRaises(RoutingError):
                validate_pattern(pattern)

    def test_split_path(self):
        self.assertEqual(split_path("/"), [])
        self.assertEqual(split_path("/a/b"), ["a", "b"])
        self.assertEqual(split_path("/a/"), ["a", ""])
        with self.assertRaises(RoutingError):
            split_path("a/b")
        with self.assertRaises(RoutingError):
            split_path(None)

    def test_match_static_param_int_wildcard(self):
        self.assertEqual(match_pattern("/api/users", "/api/users"), {})
        self.assertEqual(match_pattern("/users/{id}", "/users/42"), {"id": "42"})
        self.assertEqual(match_pattern("/users/{id:int}", "/users/42"), {"id": 42})
        self.assertEqual(match_pattern("/users/{id:int}", "/users/007"), {"id": 7})
        self.assertIsNone(match_pattern("/users/{id:int}", "/users/abc"))
        self.assertEqual(
            match_pattern("/files/*rest", "/files/a/b/c"), {"rest": "a/b/c"}
        )
        self.assertEqual(match_pattern("/files/*rest", "/files"), {"rest": ""})
        self.assertIsNone(match_pattern("/files/*rest", "/other"))
        self.assertEqual(match_pattern("/", "/"), {})
        self.assertIsNone(match_pattern("/", "/a"))
        self.assertIsNone(match_pattern("/users/{id}", "/users/"))
        self.assertIsNone(match_pattern("/users/{id}", "/users/a/extra"))

    def test_match_decodes_percent_segments(self):
        self.assertEqual(
            match_pattern("/users/{name}", "/users/a%20b"), {"name": "a b"}
        )
        self.assertEqual(
            match_pattern("/users/{name}", "/users/a%2Fb"), {"name": "a/b"}
        )
        self.assertEqual(
            match_pattern("/files/*rest", "/files/a%20b/c%2Fd"),
            {"rest": "a b/c/d"},
        )

    def test_specificity_ranking(self):
        self.assertEqual(
            pattern_specificity("/a/{x}"),
            (RANK_STATIC, RANK_PARAM),
        )
        self.assertEqual(pattern_specificity("/a/{x:int}"), (RANK_STATIC, RANK_INT))
        self.assertEqual(pattern_specificity("/a/*rest"), (RANK_STATIC, RANK_WILDCARD))

    def test_wildcard_empty_and_root_matching(self):
        self.assertEqual(match_pattern("/files/*rest", "/files/"), {"rest": ""})
        self.assertEqual(match_pattern("/*all", "/a/b"), {"all": "a/b"})
        self.assertEqual(match_pattern("/*all", "/"), {"all": ""})
        self.assertEqual(match_pattern("/a/*r", "/a"), {"r": ""})
        self.assertIsNone(match_pattern("/a/b", "/a/b/c"))

    def test_param_identifier_and_duplicate_wildcard_validation(self):
        for pattern in [
            "/{1bad}",
            "/{x-y}",
            "/*1bad",
            "/{x}/*x",
            "/{x:float}",
            "/{}",
            "/a/a*b",
        ]:
            with self.assertRaises(RoutingError):
                validate_pattern(pattern)
        self.assertEqual(match_pattern("/a/{user_id}", "/a/u1"), {"user_id": "u1"})


class QueryTests(unittest.TestCase):
    def test_parse_query_repeated_flags_plus_and_percent(self):
        self.assertEqual(
            parse_query("?a=1&a=2&flag&name=hello+world&empty=&x=a%2Fb&&"),
            {
                "a": ["1", "2"],
                "flag": [""],
                "name": ["hello world"],
                "empty": [""],
                "x": ["a/b"],
            },
        )
        self.assertEqual(parse_query(""), {})
        self.assertEqual(parse_query("?"), {})
        with self.assertRaises(RoutingError):
            parse_query(123)

    def test_build_query_sorted_encoded_and_roundtrip(self):
        self.assertEqual(
            build_query({"b": "x y", "a": ["1", "2"], "c": ""}),
            "a=1&a=2&b=x+y&c=",
        )
        self.assertEqual(build_query({}), "")
        text = build_query({"z": "a/b", "a": "café"})
        self.assertEqual(parse_query(text), {"a": ["café"], "z": ["a/b"]})
        for bad in [{"a": 1}, {"a": [1]}, {1: "a"}, "x"]:
            with self.assertRaises(RoutingError):
                build_query(bad)

    def test_build_query_empty_key_empty_values_and_none(self):
        self.assertEqual(build_query({"": "v", "a": "1"}), "=v&a=1")
        self.assertEqual(build_query({"a": []}), "")
        self.assertEqual(parse_query("a=1&&b"), {"a": ["1"], "b": [""]})
        with self.assertRaises(RoutingError):
            build_query({"a": None})


class RouterTests(unittest.TestCase):
    def setUp(self):
        self.router = Router()
        self.router.add(Route("GET", "/", "root"))
        self.router.add(Route("GET", "/users/{id}", "user"))
        self.router.add(Route("GET", "/users/{id:int}", "user-int"))
        self.router.add(Route("GET", "/users/me", "me"))
        self.router.add(Route("POST", "/users/{id}", "update-user"))
        self.router.add(Route("GET", "/files/*rest", "files"))

    def test_add_validation_is_atomic(self):
        router = Router()
        self.assertEqual(router.routes(), [])
        router.add(Route("get", "/a", "a"))
        self.assertEqual(router.routes()[0].method, "GET")
        bad_routes = [
            Route("", "/b", "b"),
            Route("GET", "/a", "a"),
            Route("GET", "/a", "other-name"),
            Route("GET", "/b", "a"),
            Route("GET", "bad", "c"),
            Route("GET", "/c/{x}/{x:int}", "e"),
        ]
        for route in bad_routes:
            with self.assertRaises(RoutingError):
                router.add(route)
        self.assertEqual([r.name for r in router.routes()], ["a"])

    def test_resolve_precedence_and_params(self):
        self.assertEqual(
            self.router.resolve("get", "/users/me"),
            {"status": 200, "route": "me", "params": {}},
        )
        self.assertEqual(
            self.router.resolve("GET", "/users/42"),
            {"status": 200, "route": "user-int", "params": {"id": 42}},
        )
        self.assertEqual(
            self.router.resolve("GET", "/users/bob"),
            {"status": 200, "route": "user", "params": {"id": "bob"}},
        )
        self.assertEqual(
            self.router.resolve("POST", "/users/42"),
            {"status": 200, "route": "update-user", "params": {"id": "42"}},
        )
        self.assertEqual(
            self.router.resolve("GET", "/files/a/b"),
            {"status": 200, "route": "files", "params": {"rest": "a/b"}},
        )
        self.assertEqual(
            self.router.resolve("GET", "/"),
            {"status": 200, "route": "root", "params": {}},
        )

    def test_resolve_404_405_and_head_fallback(self):
        self.assertEqual(
            self.router.resolve("GET", "/missing"),
            {"status": 404, "route": None, "params": {}, "allowed_methods": []},
        )
        self.assertEqual(
            self.router.resolve("DELETE", "/users/42"),
            {
                "status": 405,
                "route": None,
                "params": {},
                "allowed_methods": ["GET", "HEAD", "POST"],
            },
        )
        self.assertEqual(
            self.router.resolve("HEAD", "/users/42"),
            {"status": 200, "route": "user-int", "params": {"id": 42}},
        )
        self.assertEqual(
            self.router.resolve("HEAD", "/users/42")["route"], "user-int"
        )

    def test_resolve_invalid_path_and_tie_order(self):
        with self.assertRaises(RoutingError):
            self.router.resolve("GET", "users")
        tie = Router()
        tie.add(Route("GET", "/a/{x}", "first"))
        tie.add(Route("GET", "/a/{y}", "second"))
        self.assertEqual(tie.resolve("GET", "/a/1")["route"], "first")
        exact = Router()
        exact.add(Route("GET", "/a/*rest", "wild"))
        exact.add(Route("GET", "/a", "exact"))
        self.assertEqual(exact.resolve("GET", "/a")["route"], "exact")
        self.assertEqual(exact.resolve("GET", "/a/b")["route"], "wild")

    def test_allowed_methods_explicit_head_and_post_only(self):
        router = Router()
        router.add(Route("POST", "/only", "post-only"))
        router.add(Route("GET", "/dual", "get-dual"))
        router.add(Route("HEAD", "/dual", "head-dual"))
        self.assertEqual(
            router.resolve("GET", "/only"),
            {
                "status": 405,
                "route": None,
                "params": {},
                "allowed_methods": ["POST"],
            },
        )
        self.assertEqual(router.resolve("HEAD", "/dual")["route"], "head-dual")
        self.assertEqual(router.resolve("GET", "/dual")["route"], "get-dual")
        self.assertEqual(
            router.resolve("DELETE", "/dual")["allowed_methods"],
            ["GET", "HEAD"],
        )
        self.assertEqual(
            router.resolve("HEAD", "/only")["status"],
            405,
        )


if __name__ == "__main__":
    unittest.main()
''',
    },
    "reference_files": {
        "routing/patterns.py": r'''
"""Pattern validation and matching."""

from __future__ import annotations

import re
import urllib.parse

from .models import RoutingError

RANK_WILDCARD = 0
RANK_PARAM = 1
RANK_INT = 2
RANK_STATIC = 3
_END_SENTINEL = 4

_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PARAM_RE = re.compile(r"^\{([A-Za-z_][A-Za-z0-9_]*)(?::(int))?\}$")


def validate_pattern(pattern):
    if not isinstance(pattern, str) or not pattern.startswith("/"):
        raise RoutingError("pattern must start with /")
    if pattern == "/":
        return []
    if "?" in pattern or "#" in pattern:
        raise RoutingError("pattern cannot contain query or fragment")
    if pattern.endswith("/"):
        raise RoutingError("pattern cannot have a trailing slash")
    segments = pattern[1:].split("/")
    tokens = []
    names = set()
    for index, segment in enumerate(segments):
        if segment == "":
            raise RoutingError("empty pattern segment")
        if segment.startswith("*"):
            if index != len(segments) - 1:
                raise RoutingError("wildcard must be final")
            name = segment[1:]
            if not _NAME_RE.match(name):
                raise RoutingError("invalid wildcard name")
            if name in names:
                raise RoutingError("duplicate parameter name")
            names.add(name)
            tokens.append(("wildcard", name))
        elif "{" in segment or "}" in segment:
            match = _PARAM_RE.match(segment)
            if not match:
                raise RoutingError(f"invalid parameter segment: {segment}")
            name = match.group(1)
            if name in names:
                raise RoutingError("duplicate parameter name")
            names.add(name)
            tokens.append(("int" if match.group(2) == "int" else "param", name))
        else:
            if "*" in segment:
                raise RoutingError("wildcard must be its own segment")
            tokens.append(("static", segment))
    return tokens


def split_path(path):
    if not isinstance(path, str) or not path.startswith("/"):
        raise RoutingError("path must start with /")
    if "?" in path or "#" in path:
        raise RoutingError("path must not include query or fragment")
    if path == "/":
        return []
    return path[1:].split("/")


def match_pattern(pattern, path):
    tokens = validate_pattern(pattern)
    segments = split_path(path)
    params = {}
    index = 0
    for kind, value in tokens:
        if kind == "wildcard":
            rest = segments[index:]
            params[value] = "/".join(
                urllib.parse.unquote(segment) for segment in rest
            )
            return params
        if index >= len(segments):
            return None
        raw = segments[index]
        index += 1
        segment = urllib.parse.unquote(raw)
        if kind == "static":
            if segment == "" or segment != value:
                return None
        elif kind == "param":
            if segment == "":
                return None
            params[value] = segment
        else:
            if segment == "" or not segment.isascii() or not segment.isdigit():
                return None
            params[value] = int(segment)
    if index != len(segments):
        return None
    return params


def pattern_specificity(pattern):
    tokens = validate_pattern(pattern)
    ranks = {
        "static": RANK_STATIC,
        "int": RANK_INT,
        "param": RANK_PARAM,
        "wildcard": RANK_WILDCARD,
    }
    return tuple(ranks[kind] for kind, _ in tokens)
''',
        "routing/query.py": r'''
"""Query string helpers."""

from __future__ import annotations

import urllib.parse

from .models import RoutingError


def parse_query(query):
    if query is None:
        return {}
    if not isinstance(query, str):
        raise RoutingError("query must be a string")
    if query.startswith("?"):
        query = query[1:]
    if not query:
        return {}
    result = {}
    for part in query.split("&"):
        if part == "":
            continue
        if "=" in part:
            key, value = part.split("=", 1)
        else:
            key, value = part, ""
        key = urllib.parse.unquote_plus(key)
        value = urllib.parse.unquote_plus(value)
        result.setdefault(key, []).append(value)
    return result


def build_query(params):
    if not isinstance(params, dict):
        raise RoutingError("params must be a dict")
    for key in params:
        if not isinstance(key, str):
            raise RoutingError("query keys must be strings")
    parts = []
    for key in sorted(params):
        value = params[key]
        if isinstance(value, (list, tuple)):
            values = list(value)
        else:
            values = [value]
        for item in values:
            if not isinstance(item, str):
                raise RoutingError("query values must be strings")
            parts.append(
                f"{urllib.parse.quote_plus(key)}={urllib.parse.quote_plus(item)}"
            )
    return "&".join(parts)
''',
        "routing/router.py": r'''
"""Route registry and dispatch."""

from __future__ import annotations

import re

from .models import Route, RoutingError
from .patterns import match_pattern, pattern_specificity, validate_pattern

_METHOD_RE = re.compile(r"^[A-Za-z]+$")


def _normalize_method(method):
    if not isinstance(method, str) or not _METHOD_RE.match(method):
        raise RoutingError(f"invalid method: {method!r}")
    return method.upper()


class Router:
    def __init__(self):
        self._routes = []

    def routes(self):
        return list(self._routes)

    def add(self, route):
        if not isinstance(route, Route):
            raise RoutingError("expected Route")
        method = _normalize_method(route.method)
        if not isinstance(route.name, str) or not route.name.strip():
            raise RoutingError("route name must be non-empty")
        validate_pattern(route.pattern)
        for existing in self._routes:
            if existing.method == method and existing.pattern == route.pattern:
                raise RoutingError("duplicate method+pattern route")
            if existing.name == route.name:
                raise RoutingError("duplicate route name")
        stored = Route(method=method, pattern=route.pattern, name=route.name)
        self._routes.append(stored)
        return stored

    def resolve(self, method, path):
        method = _normalize_method(method)
        matches = []
        for index, route in enumerate(self._routes):
            params = match_pattern(route.pattern, path)
            if params is not None:
                matches.append(
                    (
                        index,
                        route,
                        params,
                        pattern_specificity(route.pattern) + (4,),
                    )
                )
        if not matches:
            return {
                "status": 404,
                "route": None,
                "params": {},
                "allowed_methods": [],
            }
        allowed = sorted({route.method for _, route, _, _ in matches})
        if "GET" in allowed and "HEAD" not in allowed:
            allowed = sorted(set(allowed) | {"HEAD"})
        candidates = [item for item in matches if item[1].method == method]
        if not candidates and method == "HEAD":
            candidates = [item for item in matches if item[1].method == "GET"]
        if not candidates:
            return {
                "status": 405,
                "route": None,
                "params": {},
                "allowed_methods": allowed,
            }
        index, route, params, specificity = max(
            candidates, key=lambda item: (item[3], -item[0])
        )
        return {
            "status": 200,
            "route": route.name,
            "params": params,
        }
''',
    },
    "hidden_checks": {
        "routing_hidden.py": r'''
from routing import (
    Route,
    Router,
    RoutingError,
    build_query,
    match_pattern,
    parse_query,
    pattern_specificity,
    split_path,
    validate_pattern,
)


def check_pattern_validation_edges():
    validate_pattern("/a/b")
    validate_pattern("/a/{x:int}")
    validate_pattern("/a/*rest")
    bad = [
        "", "/", "/a/", "/a//b", "/{x}/{x}", "/{x}/{x:int}", "/{x}/*x",
        "/{x}/{y", "/a/{x:float}", "/a/*rest/b", "/a/*", "/a/b*", "/a/{1x}",
        "/a/*rest?x=1", 5,
    ]
    for pattern in bad:
        if pattern == "/":
            continue
        try:
            validate_pattern(pattern)
        except RoutingError:
            continue
        raise AssertionError(f"expected rejection for {pattern!r}")
    assert validate_pattern("/") == []
    return "pattern validation edges"


def check_matching_decoding_wildcard_and_empties():
    assert match_pattern("/a/{x:int}", "/a/000") == {"x": 0}
    assert match_pattern("/a/{x:int}", "/a/-1") is None
    assert match_pattern("/a/{x:int}", "/a/１２") is None
    assert match_pattern("/a/{x}", "/a/") is None
    assert match_pattern("/a/{x}", "/a//") is None
    assert match_pattern("/a/{x}", "/a/a%2Fb") == {"x": "a/b"}
    assert match_pattern("/a/*rest", "/a/") == {"rest": ""}
    assert match_pattern("/a/*rest", "/a/x%2Fy/z%20w") == {"rest": "x/y/z w"}
    assert match_pattern("/a", "/a/") is None
    try:
        split_path("/a?x=1")
    except RoutingError:
        pass
    else:
        raise AssertionError("query in path accepted")
    return "decoding and empty segment matching"


def check_specificity_precedence_and_ties():
    router = Router()
    router.add(Route("GET", "/{x}/users/{id}", "left-param"))
    router.add(Route("GET", "/api/{x}/{id}", "api-param"))
    router.add(Route("GET", "/api/users/{id}", "api-users"))
    router.add(Route("GET", "/api/users/{id:int}", "api-users-int"))
    router.add(Route("GET", "/api/*rest", "wild"))
    assert router.resolve("GET", "/api/users/42")["route"] == "api-users-int"
    assert router.resolve("GET", "/api/users/bob")["route"] == "api-users"
    assert router.resolve("GET", "/api/other/9")["route"] == "api-param"
    assert router.resolve("GET", "/api/x")["route"] == "wild"
    assert router.resolve("GET", "/z/users/9")["route"] == "left-param"
    tie = Router()
    tie.add(Route("GET", "/{a}/x", "one"))
    tie.add(Route("GET", "/{b}/x", "two"))
    assert tie.resolve("GET", "/q/x")["route"] == "one"
    return "specificity and declaration ties"


def check_router_validation_atomicity_and_duplicates():
    router = Router()
    router.add(Route("get", "/a", "a"))
    bad = [
        Route("GET", "/a", "other"),
        Route("GET", "/b", "a"),
        Route("GE T", "/c", "c"),
        Route("GET", "/c", " "),
        Route("GET", "/c/{x}/{x:int}", "c"),
        Route("HEAD", "/d", "a"),
    ]
    for route in bad:
        try:
            router.add(route)
        except RoutingError:
            continue
        raise AssertionError(f"expected rejection for {route!r}")
    assert [r.name for r in router.routes()] == ["a"]
    assert router.routes()[0].method == "GET"
    return "atomic add and uniqueness"


def check_resolve_405_head_and_path_errors():
    router = Router()
    router.add(Route("GET", "/items/{id}", "get-item"))
    router.add(Route("POST", "/items/{id}", "post-item"))
    router.add(Route("HEAD", "/special", "head-special"))
    router.add(Route("GET", "/special", "get-special"))
    assert router.resolve("DELETE", "/items/1") == {
        "status": 405,
        "route": None,
        "params": {},
        "allowed_methods": ["GET", "HEAD", "POST"],
    }
    assert router.resolve("DELETE", "/none") == {
        "status": 404,
        "route": None,
        "params": {},
        "allowed_methods": [],
    }
    assert router.resolve("HEAD", "/items/1") == {
        "status": 200,
        "route": "get-item",
        "params": {"id": "1"},
    }
    assert router.resolve("HEAD", "/special")["route"] == "head-special"
    router2 = Router()
    router2.add(Route("POST", "/only-post", "p"))
    assert router2.resolve("GET", "/only-post") == {
        "status": 405,
        "route": None,
        "params": {},
        "allowed_methods": ["POST"],
    }
    for bad_path in ["items", "", "/a?b=1", "/a#c"]:
        try:
            router.resolve("GET", bad_path)
        except RoutingError:
            continue
        raise AssertionError(f"expected path error for {bad_path!r}")
    return "405, HEAD fallback, path validation"


def check_query_parse_and_build_edges():
    assert parse_query("?" + "a=1&&b&c=x+y&c=%E2%9C%93") == {
        "a": ["1"],
        "b": [""],
        "c": ["x y", "✓"],
    }
    assert parse_query("=v&x=") == {"": ["v"], "x": [""]}
    assert parse_query(None) == {}
    assert build_query({"b": ["2", "1"], "a": "x y"}) == "a=x+y&b=2&b=1"
    assert build_query({}) == ""
    assert parse_query(build_query({"k": ["a b", "c&d"], "z": "ü"})) == {
        "k": ["a b", "c&d"],
        "z": ["ü"],
    }
    for bad in [123, ["a"], {"a": 1}, {"a": [None]}, {1: "x"}]:
        try:
            if isinstance(bad, (int, list)):
                parse_query(bad)
            else:
                build_query(bad)
        except RoutingError:
            continue
        raise AssertionError(f"expected query error for {bad!r}")
    return "query encoding/decoding edges"


def check_router_leftmost_specificity_and_wildcard_edges():
    router = Router()
    router.add(Route("GET", "/x/*rest", "wild"))
    router.add(Route("GET", "/x/{a}", "param"))
    router.add(Route("GET", "/x/{a:int}", "int"))
    router.add(Route("GET", "/x/static", "static"))
    router.add(Route("GET", "/x/static/*rest", "static-wild"))
    assert router.resolve("GET", "/x/42")["route"] == "int"
    assert router.resolve("GET", "/x/abc")["route"] == "param"
    assert router.resolve("GET", "/x/static")["route"] == "static"
    assert router.resolve("GET", "/x/static/a/b")["route"] == "static-wild"
    assert router.resolve("GET", "/x/a/b")["route"] == "wild"
    assert router.resolve("GET", "/x/static/a")["params"] == {"rest": "a"}
    leftmost = Router()
    leftmost.add(Route("GET", "/a/{x}/c", "first"))
    leftmost.add(Route("GET", "/{y}/b/c", "second"))
    assert leftmost.resolve("GET", "/a/b/c")["route"] == "first"
    assert leftmost.resolve("GET", "/z/b/c")["route"] == "second"
    return "leftmost static precedence and wildcard ordering"


def check_query_more_decoding_and_errors():
    assert parse_query("k=%E2%9C%93&plus=a+b&empty&x=1=2") == {
        "k": ["✓"],
        "plus": ["a b"],
        "empty": [""],
        "x": ["1=2"],
    }
    assert build_query({"z": ["a b", "c"], " ": "="}) == "+=%3D&z=a+b&z=c"
    assert parse_query(build_query({" ": "="})) == {" ": ["="]}
    for bad in [{"a": ("ok", 1)}, {"a": "ok", 1: "x"}]:
        try:
            build_query(bad)
        except RoutingError:
            continue
        raise AssertionError(f"expected query build error for {bad!r}")
    return "query extended decoding and validation"
''',
    },
}

