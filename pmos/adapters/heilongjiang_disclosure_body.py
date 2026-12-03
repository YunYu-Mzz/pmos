"""Classify the body field of an already-bound Heilongjiang directory row."""

from dataclasses import dataclass
from html import unescape
import re
from typing import Literal
from unicodedata import category, normalize

from ..faults import Fault


@dataclass(frozen=True)
class DisclosureBodyEvidence:
    kind: Literal["empty_string", "formatting_only", "title_mirror", "readable_non_title"]
    decoded_utf8_bytes: int


_MARKUP_START = re.compile(r"<(?=[a-zA-Z/!?])")
_ATTR_VALUE = r"""\s*=\s*(?:"[^"]*"|'[^']*')"""
_ATTRIBUTE = re.compile(rf"\s+(class|style){_ATTR_VALUE}", re.ASCII | re.IGNORECASE)
_TAG = re.compile(rf"<(/?)(p|span|strong|br)((?:\s+(?:class|style){_ATTR_VALUE})*)\s*(/?)>",
                  re.ASCII | re.IGNORECASE)


def _project_text(source):
    # Check raw tag boundaries before decoding entities in text. Browser error
    # recovery could silently discard malformed tags or turn them into text.
    parts, stack, position = [], [], 0
    fault = Fault("heilongjiang_disclosure_body_markup_unreviewed", "site_data")
    while (start := _MARKUP_START.search(source, position)) is not None:
        parts.append(unescape(source[position:start.start()]))
        token = _TAG.match(source, start.start())
        if not token:
            raise fault
        end, name, attrs, self_closing = token.groups()
        tag = name.lower()
        attributes = [match[1].lower() for match in _ATTRIBUTE.finditer(attrs)]
        if len(set(attributes)) != len(attributes):
            raise fault
        if end:
            if attrs or self_closing or not stack or stack.pop() != tag:
                raise fault
        elif tag != "br":
            if self_closing:
                raise fault
            stack.append(tag)
        if tag in {"p", "br"}:
            parts.append("\n")
        position = token.end()
    if stack:
        raise fault
    parts.append(unescape(source[position:]))
    return "".join(parts)


def _comparable(text):
    return "".join(normalize("NFKC", text).split())


def classify_disclosure_body(row: dict) -> DisclosureBodyEvidence:
    """Return counts/shape only; the caller keeps the unmodified source row.

    The fixed text projection compares body and title without interpreting CSS,
    treating a title as HTML, or inferring coverage, publication dates or metrics.
    """
    if not isinstance(row, dict) or type(row.get("title")) is not str or type(row.get("content")) is not str:
        raise Fault("heilongjiang_disclosure_body_string_fields_required", "site_data")
    content, title = row["content"], row["title"]
    try:
        size = len(content.encode("utf-8"))
        title.encode("utf-8")
    except UnicodeError:
        raise Fault("heilongjiang_disclosure_body_invalid_unicode", "site_data") from None
    if not content:
        return DisclosureBodyEvidence("empty_string", size)

    text = _comparable(_project_text(content))
    if any(category(char) == "Cc" for char in text):
        raise Fault("heilongjiang_disclosure_body_invalid_unicode", "site_data")
    if all(category(char) == "Cf" for char in text):
        return DisclosureBodyEvidence("formatting_only", size)
    if text == _comparable(title):
        return DisclosureBodyEvidence("title_mirror", size)
    return DisclosureBodyEvidence("readable_non_title", size)
