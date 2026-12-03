"""The two approved HL236 writes, separate from attachment business traffic."""
from __future__ import annotations

import asyncio
import json
import math
from posixpath import normpath
import re
from urllib.parse import unquote

from . import platform

APPROVAL = "可以，放行这两个请求"
APPROVAL_REF = "/approval"
CATEGORY = "attachment_preopen_write"
PATHS = ("/px-settlement-infpubmeex/ipMemberBrowseHistory/addOne",
         "/px-settlement-infpubquery/ipSearchApply/readingAdd")
_RESERVED = tuple(path.lower() for path in PATHS)
_ENVELOPE_FIELDS = frozenset({"status", "code", "message", "msg", "data", "success", "result", "error"})
_SHAPE_TYPES = {dict: "object", list: "array", str: "string", int: "number", float: "number",
                bool: "boolean", type(None): "null"}
_CHALLENGE = re.compile(r"验证码|captcha|geetest_holder|nc-container|yidun_control|slider-verify", re.I)


def reserved_route(path):
    """Reserve spelling variants for refusal; authorization uses the literal URL."""
    decoded = unquote(path).replace("\\", "/")
    key = normpath("/" + "/".join(part.split(";", 1)[0] for part in decoded.split("/")).lstrip("/")).lower()
    return any(key == route or key.startswith(route + "/") for route in _RESERVED)


def _shape(value, depth=0):
    result = {"type": _SHAPE_TYPES[type(value)]}
    if depth < 3 and isinstance(value, dict):
        fields = {key: _shape(value[key], depth + 1) for key in sorted(_ENVELOPE_FIELDS & value.keys())}
        result.update(fields=fields, other_fields=len(value) - len(fields))
    elif depth < 3 and isinstance(value, list):
        result.update(items=len(value), sample_types=sorted({_SHAPE_TYPES[type(item)] for item in value[:16]}))
    return result


def response_evidence(payload, media):
    """Retain types and envelope field names; do not copy arbitrary keys or values."""
    if not payload:
        return None, {"type": "empty"}, None
    if len(payload) > 64 * 1024:
        raise ValueError("preopen_write_response_too_large")
    try:
        value = json.loads(payload)
    except (ValueError, RecursionError):
        text = payload.decode("utf-8", "replace")
        kind = "html" if media == "text/html" or re.match(r"\s*<(?:!doctype|html|form)\b", text, re.I) else "non_json"
        shape, code = {"type": kind}, None
    else:
        shape = _shape(value)
        code = platform.business_status(value)
        if code and not re.fullmatch(r"[0-9]{1,6}", code):
            code = None
        text = platform.message_text(value) if isinstance(value, dict) else value if isinstance(value, str) else ""
    if _CHALLENGE.search(text):
        protection = "observation_captcha"
    elif re.search(r"访问频繁|稍后再试", text) or platform.RATE_LIMIT_TEXT.search(text) or platform.NETWORK_CHANGED_TEXT.search(text):
        protection = "observation_rate_limited"
    else:
        protection = None
    return code, shape, protection


class WriteStarts:
    """Keep only bounded CDP start metadata for exact, paused parent POSTs."""

    def __init__(self, origin, root, loader, *, paths=PATHS):
        self.origin, self.root, self.loader = origin, root, loader
        self.paths = frozenset(paths)
        self.starts = {}
        self.changed = asyncio.Event()
        self.overflow = False

    def observe(self, event):
        request = event.get("request", {})
        url = request.get("url", "")
        path = url[len(self.origin):] if url.startswith(self.origin) else None
        key, wall_time = event.get("requestId"), event.get("wallTime")
        if (path not in self.paths or request.get("method") != "POST"
                or event.get("frameId") != self.root or not self.loader or event.get("loaderId") != self.loader
                or event.get("type") not in ("XHR", "Fetch") or not key):
            return
        if len(self.starts) >= 16:
            self.overflow = True
        else:
            self.starts[key] = ((path, wall_time * 1000) if event.get("redirectResponse") is None
                                and type(wall_time) in (int, float) and math.isfinite(wall_time) else None)
        self.changed.set()

    async def start(self, event, path, timeout):
        if not (key := event.get("networkId")):
            return None
        try:
            async with asyncio.timeout(min(.35, timeout)):
                while key not in self.starts and not self.overflow:
                    self.changed.clear()
                    await self.changed.wait()
        except TimeoutError:
            return None
        started = self.starts.pop(key, None)
        if not self.overflow and started and started[0] == path:
            return started[1]
