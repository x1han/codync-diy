"""API pipeline expansion: content negotiation and HMAC request signing."""

NEGOTIATE_REFERENCE = r'''
"""Accept header parsing and media type negotiation."""

from __future__ import annotations

import re

from .models import PipelineError

_TOKEN = r"[A-Za-z0-9!#$%&'*+.^_`|~-]+"
_MEDIA_RE = re.compile(rf"^({_TOKEN}|\*)/({_TOKEN}|\*)$")
_PARAM_RE = re.compile(rf"^({_TOKEN})=(.*)$")
_Q_RE = re.compile(r"^(?:0(?:\.[0-9]{1,3})?|1(?:\.0{1,3})?)$")


def _parse_q(raw):
    if not isinstance(raw, str) or not _Q_RE.match(raw):
        raise PipelineError(f"invalid q value: {raw!r}")
    if raw == "1" or raw.startswith("1."):
        return 1000 if raw in ("1", "1.0", "1.00", "1.000") else 1000
    if "." not in raw:
        return 0
    whole, frac = raw.split(".", 1)
    return int(frac.ljust(3, "0"))


def _parse_media(raw, allow_wildcards=True):
    if not isinstance(raw, str) or not raw:
        raise PipelineError("media range must be a non-empty string")
    match = _MEDIA_RE.match(raw)
    if not match:
        raise PipelineError(f"invalid media range: {raw!r}")
    type_, subtype = match.group(1).lower(), match.group(2).lower()
    if not allow_wildcards and ("*" in type_ or "*" in subtype):
        raise PipelineError("offered media types cannot contain wildcards")
    if type_ == "*" and subtype != "*":
        raise PipelineError("invalid wildcard media range")
    return type_, subtype


def parse_accept(value):
    if not isinstance(value, str) or not value.strip():
        raise PipelineError("accept header must be a non-empty string")
    entries = []
    for index, part in enumerate(value.split(",")):
        part = part.strip()
        if not part:
            raise PipelineError("empty media range in accept header")
        pieces = part.split(";")
        type_, subtype = _parse_media(pieces[0].strip())
        params = {}
        q_milli = 1000
        for raw_param in pieces[1:]:
            raw_param = raw_param.strip()
            match = _PARAM_RE.match(raw_param)
            if not match:
                raise PipelineError(f"invalid accept parameter: {raw_param!r}")
            name = match.group(1).lower()
            param_value = match.group(2).strip()
            if not param_value:
                raise PipelineError(f"empty accept parameter value: {raw_param!r}")
            if name in params:
                raise PipelineError(f"duplicate accept parameter: {name}")
            if name == "q":
                q_milli = _parse_q(param_value)
                params[name] = param_value
            else:
                params[name] = param_value
        entries.append(
            {
                "media": f"{type_}/{subtype}",
                "type": type_,
                "subtype": subtype,
                "q": q_milli,
                "params": params,
                "order": index,
            }
        )
    return entries


def negotiate(accept_header, offered):
    if not isinstance(offered, (list, tuple)) or not offered:
        raise PipelineError("offered media types must be a non-empty list or tuple")
    offered_list = []
    for index, item in enumerate(offered):
        type_, subtype = _parse_media(item, allow_wildcards=False)
        offered_list.append((f"{type_}/{subtype}", type_, subtype, index))
    accepted = parse_accept(accept_header)
    candidates = []
    for media, type_, subtype, offered_index in offered_list:
        matches = []
        for entry in accepted:
            type_match = entry["type"] == "*" or entry["type"] == type_
            subtype_match = entry["subtype"] == "*" or entry["subtype"] == subtype
            if entry["type"] == "*":
                subtype_match = entry["subtype"] == "*"
            if not (type_match and subtype_match):
                continue
            if entry["type"] == "*":
                specificity = 0
            elif entry["subtype"] == "*":
                specificity = 1
            else:
                specificity = 2
            matches.append((specificity, entry["q"], -entry["order"], entry))
        if not matches:
            continue
        best = max(matches, key=lambda item: (item[0], item[1], item[2]))
        specificity, q_milli, _, entry = best
        if q_milli == 0:
            continue
        candidates.append((q_milli, specificity, -offered_index, media, entry["media"]))
    if not candidates:
        return None
    q_milli, specificity, _, media, matched = max(candidates)
    return {"offered": media, "matched": matched, "q": q_milli, "specificity": specificity}
'''

SIGNING_REFERENCE = r'''
"""HMAC request signing and verification."""

from __future__ import annotations

import hashlib
import hmac
import re

from .headers import canonicalize_headers
from .models import PipelineError

_SIGNATURE_RE = re.compile(r"^sha256=([0-9a-f]{64})$")
_DIGITS_RE = re.compile(r"^[0-9]+$")


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _body_bytes(body):
    if isinstance(body, bytes):
        return body
    if isinstance(body, str):
        return body.encode("utf-8")
    raise PipelineError("body must be bytes or str")


def _validate_args(secret, method, path, timestamp):
    if not isinstance(secret, str) or not secret:
        raise PipelineError("secret must be a non-empty string")
    if not isinstance(method, str) or not method.strip():
        raise PipelineError("method must be a non-empty string")
    if not isinstance(path, str) or not path.startswith("/") or "?" in path or "#" in path:
        raise PipelineError("path must start with '/' and contain no query or fragment")
    if not _is_int(timestamp) or timestamp < 0:
        raise PipelineError("timestamp must be a non-negative integer")
    return method.strip().upper()


def _canonical_string(method_upper, path, timestamp, canon_headers, body):
    lines = [method_upper, path, str(timestamp)]
    for name in sorted(canon_headers):
        lines.append(f"{name}:{canon_headers[name]}")
    body_hash = hashlib.sha256(_body_bytes(body)).hexdigest()
    lines.append(body_hash)
    return "\n".join(lines)


def _strip_specials(headers):
    canonical = canonicalize_headers(headers)
    canonical.pop("x-timestamp", None)
    canonical.pop("x-signature", None)
    return canonical


def sign_request(secret, method, path, headers, body, timestamp):
    method_upper = _validate_args(secret, method, path, timestamp)
    canonical_headers = _strip_specials(headers)
    canonical = _canonical_string(method_upper, path, timestamp, canonical_headers, body)
    digest = hmac.new(
        secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    result = dict(canonical_headers)
    result["x-timestamp"] = str(timestamp)
    result["x-signature"] = f"sha256={digest}"
    return result


def verify_request(
    secret,
    method,
    path,
    headers,
    body,
    *,
    now=None,
    tolerance_seconds=300,
):
    if not isinstance(secret, str) or not secret:
        raise PipelineError("secret must be a non-empty string")
    if not isinstance(method, str) or not method.strip():
        raise PipelineError("method must be a non-empty string")
    if not isinstance(path, str) or not path.startswith("/") or "?" in path or "#" in path:
        raise PipelineError("path must start with '/' and contain no query or fragment")
    if not _is_int(tolerance_seconds) or tolerance_seconds < 0:
        raise PipelineError("tolerance_seconds must be a non-negative integer")
    if now is not None and (not _is_int(now) or now < 0):
        raise PipelineError("now must be a non-negative integer")
    _body_bytes(body)
    canonical = canonicalize_headers(headers)
    signature = canonical.get("x-signature")
    timestamp_raw = canonical.get("x-timestamp")
    if not isinstance(signature, str) or not isinstance(timestamp_raw, str):
        return False
    sig_match = _SIGNATURE_RE.match(signature)
    if not sig_match or not _DIGITS_RE.match(timestamp_raw):
        return False
    timestamp = int(timestamp_raw)
    if now is not None:
        if timestamp > now + tolerance_seconds:
            return False
        if now - timestamp > tolerance_seconds:
            return False
    method_upper = method.strip().upper()
    canon_headers = dict(canonical)
    canon_headers.pop("x-timestamp", None)
    canon_headers.pop("x-signature", None)
    expected = _canonical_string(method_upper, path, timestamp, canon_headers, body)
    digest = hmac.new(
        secret.encode("utf-8"), expected.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(f"sha256={digest}", signature)
'''

NEGOTIATE_BUGGY = (
    NEGOTIATE_REFERENCE
    .replace(
        "def _parse_q(raw):\n    if not isinstance(raw, str) or not _Q_RE.match(raw):\n        raise PipelineError(f\"invalid q value: {raw!r}\")\n    if raw == \"1\" or raw.startswith(\"1.\"):\n        return 1000 if raw in (\"1\", \"1.0\", \"1.00\", \"1.000\") else 1000\n    if \".\" not in raw:\n        return 0\n    whole, frac = raw.split(\".\", 1)\n    return int(frac.ljust(3, \"0\"))",
        "def _parse_q(raw):\n    try:\n        return int(float(raw) * 1000)\n    except (TypeError, ValueError) as exc:\n        raise PipelineError(f\"invalid q value: {raw!r}\") from exc",
    )
    .replace(
        "            matches.append((specificity, entry[\"q\"], -entry[\"order\"], entry))\n        if not matches:\n            continue\n        best = max(matches, key=lambda item: (item[0], item[1], item[2]))\n        specificity, q_milli, _, entry = best\n        if q_milli == 0:\n            continue\n        candidates.append((q_milli, specificity, -offered_index, media, entry[\"media\"]))",
        "            matches.append((specificity, entry[\"q\"], -entry[\"order\"], entry))\n        if not matches:\n            continue\n        best = max(matches, key=lambda item: (item[0], item[2]))\n        specificity, q_milli, _, entry = best\n        candidates.append((specificity, q_milli, -offered_index, media, entry[\"media\"]))",
    )
    .replace(
        "    q_milli, specificity, _, media, matched = max(candidates)\n    return {\"offered\": media, \"matched\": matched, \"q\": q_milli, \"specificity\": specificity}",
        "    specificity, q_milli, _, media, matched = max(candidates)\n    return {\"offered\": media, \"matched\": matched, \"q\": q_milli, \"specificity\": specificity}",
    )
)

SIGNING_BUGGY = (
    SIGNING_REFERENCE
    .replace(
        "    return method.strip().upper()",
        "    return method",
    )
    .replace(
        "    for name in sorted(canon_headers):\n        lines.append(f\"{name}:{canon_headers[name]}\")",
        "    for name, value in canon_headers.items():\n        lines.append(f\"{name}:{value}\")",
    )
    .replace(
        "    if now is not None:\n        if timestamp > now + tolerance_seconds:\n            return False\n        if now - timestamp > tolerance_seconds:\n            return False",
        "    if now is not None:\n        if now - timestamp > tolerance_seconds:\n            return False",
    )
    .replace(
        "    if not _is_int(tolerance_seconds) or tolerance_seconds < 0:\n        raise PipelineError(\"tolerance_seconds must be a non-negative integer\")\n",
        "",
    )
    .replace(
        "    method_upper = method.strip().upper()",
        "    method_upper = method",
    )
)

TESTS = r'''

from pipeline.negotiate import negotiate, parse_accept


class PipelineExpansionTests(unittest.TestCase):
    def test_parse_accept_validation_and_order(self):
        entries = parse_accept("text/html;q=0.8;level=1, application/json, */*;q=0.1")
        self.assertEqual(
            [(e["media"], e["q"], e["params"]) for e in entries],
            [
                ("text/html", 800, {"q": "0.8", "level": "1"}),
                ("application/json", 1000, {}),
                ("*/*", 100, {"q": "0.1"}),
            ],
        )
        for bad in [
            "",
            "text/html,",
            "text/html;q=abc",
            "text/html;q=1.5",
            "text/html;q=-1",
            "text/html;q=0.1234",
            "text/html;bad",
            "text/html;q=0.5;q=0.6",
            "*/html",
            "text/html/extra",
            None,
        ]:
            with self.assertRaises(PipelineError):
                parse_accept(bad)

    def test_negotiate_q_specificity_order_and_zero(self):
        offered = ["text/html", "application/json", "text/plain"]
        result = negotiate("text/*;q=0.5, application/json;q=0.9, text/html;q=0.2", offered)
        self.assertEqual(
            result,
            {"offered": "application/json", "matched": "application/json", "q": 900, "specificity": 2},
        )
        result2 = negotiate("text/html;q=0, text/*;q=0.4, */*;q=0.1", offered)
        self.assertEqual(result2["offered"], "text/plain")
        self.assertEqual(result2["matched"], "text/*")
        self.assertEqual(result2["q"], 400)
        self.assertIsNone(negotiate("image/png", offered))
        self.assertIsNone(negotiate("text/html;q=0", ["text/html"]))

    def test_negotiate_specificity_overrides_higher_wildcard(self):
        result = negotiate(
            "*/*;q=0.9, text/html;q=0.1",
            ["application/json", "text/html"],
        )
        self.assertEqual(result["offered"], "application/json")
        self.assertEqual(result["q"], 900)
        result2 = negotiate(
            "*/*;q=0.9, text/html;q=0.1",
            ["text/html"],
        )
        self.assertEqual(result2["offered"], "text/html")
        self.assertEqual(result2["matched"], "text/html")
        self.assertEqual(result2["q"], 100)

    def test_negotiate_validation(self):
        with self.assertRaises(PipelineError):
            negotiate("", [])
        with self.assertRaises(PipelineError):
            negotiate("text/html", [])
        with self.assertRaises(PipelineError):
            negotiate("text/html", ["*/*"])
        with self.assertRaises(PipelineError):
            negotiate("text/html", ["bad"])
        with self.assertRaises(PipelineError):
            negotiate("text/html", "text/html")
        # Offered order breaks exact ties.
        result = negotiate("text/html, application/json", ["application/json", "text/html"])
        self.assertEqual(result["offered"], "application/json")
'''

HIDDEN = r'''

from pipeline.negotiate import negotiate, parse_accept


def check_accept_parse_q_and_params_edges():
    entries = parse_accept(" text/html ; q=1 ; level=1 , application/json;q=0.000 , */* ; q=0.5 ")
    assert [(e["media"], e["q"]) for e in entries] == [
        ("text/html", 1000),
        ("application/json", 0),
        ("*/*", 500),
    ], entries
    for bad in [
        "",
        "text/html;",
        "text/html;q=2",
        "text/html;q=0.1234",
        "text/html;q=.5",
        "text/html;q=+0.5",
        "text/html;=1",
        "text/html;level=",
        "*/json",
        "text/html, ",
        "a/b/c",
        5,
    ]:
        try:
            parse_accept(bad)
        except PipelineError:
            continue
        raise AssertionError(f"expected accept rejection for {bad!r}")
    return "accept q and parameter edges"


def check_negotiate_precedence_and_exclusions():
    offered = ["text/html", "application/json", "text/plain"]
    result = negotiate(
        "text/*;q=0.2, application/json;q=0.8, text/html;q=0.1, */*;q=0.3",
        offered,
    )
    assert result == {
        "offered": "application/json",
        "matched": "application/json",
        "q": 800,
        "specificity": 2,
    }, result
    assert negotiate("image/*", offered) is None
    assert negotiate("*/*;q=0", offered) is None
    assert negotiate("text/html;q=0, */*;q=0.5", offered)["offered"] == "application/json"
    wildcard_low = negotiate("*/*;q=0.9, text/html;q=0.1", ["text/html", "application/json"])
    assert wildcard_low["offered"] == "application/json", wildcard_low
    specific_low = negotiate("*/*;q=0.9, text/html;q=0.1", ["text/html"])
    assert specific_low["offered"] == "text/html" and specific_low["q"] == 100, specific_low
    return "negotiation precedence and exclusions"


def check_negotiate_tie_order_and_offered_validation():
    result = negotiate("text/*, application/*", ["application/json", "text/html"])
    assert result["offered"] == "application/json", result
    result2 = negotiate("text/*, application/*", ["text/html", "application/json"])
    assert result2["offered"] == "text/html", result2
    for offered in [[], "text/html", ["*/*"], ["text"], ["text/html;q=1"], [5]]:
        try:
            negotiate("text/html", offered)
        except PipelineError:
            continue
        raise AssertionError(f"expected offered rejection for {offered!r}")
    return "tie order and offered validation"

'''

EXTENSION = {
    "files": {
        "pipeline/negotiate.py": NEGOTIATE_BUGGY,
    },
    "reference_files": {
        "pipeline/negotiate.py": NEGOTIATE_REFERENCE,
    },
    "tests": TESTS,
    "hidden_checks": {"pipeline_hidden.py": HIDDEN},
    "objective": (
        "negotiate.parse_accept strictly parses comma-separated media ranges type/subtype with optional ;params "
        "name=value (duplicates rejected, non-empty values), supports */* and type/* wildcards, q in "
        "0..1 with up to 3 decimals converted to integer milli, rejects malformed/empty ranges or non-str; "
        "negotiate(accept_header, offered) validates non-empty offered concrete media list (no wildcards/params), "
        "for each offered picks the most specific matching accept range (exact > type/* > */*; within same "
        "specificity higher q then earlier order), excludes q=0, and selects the offered media maximizing "
        "(q, specificity, -offered index), returning {offered, matched, q, specificity} or None."
    ),
}
