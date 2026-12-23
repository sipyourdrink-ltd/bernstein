"""PII and credential redaction for logging and persisted traces.

The filter replaces recognised PII and credential shapes in the formatted log
message. Install it after configuring the handlers that emit those messages.

Usage::

    from bernstein.core.observability.log_redact import install_pii_filter

    install_pii_filter()          # attaches to root logger and its handlers
    install_pii_filter(logger)    # attaches to a specific logger and its handlers
"""

from __future__ import annotations

import logging
import math
import re
from collections import Counter

from bernstein.core.security.luhn import luhn_check

# ---------------------------------------------------------------------------
# PII patterns - kept in sync with memory_sanitizer._PII_RULES
# ---------------------------------------------------------------------------

_PII_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "email",
        re.compile(r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}\b"),
    ),
    (
        "phone",
        re.compile(r"(?:\+\d{1,3}[\s\-])?\(?\d{3}\)?[\s.\-]\d{3}[\s.\-]\d{4}\b"),
    ),
    (
        "ssn",
        re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    ),
    (
        "credit_card",
        re.compile(r"\b(?:\d{4}[\s\-]?){3}\d{4}\b"),
    ),
]

_REDACTED = "[REDACTED]"


# Adapted from brand-impersonation-detector, bid/redact.py (Apache-2.0).
_IBAN_START = re.compile(r"(?<![A-Za-z0-9])[A-Z]{2}[0-9]{2}")
_IBAN_BODY = re.compile(r"(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?(?![A-Za-z0-9])")


def _iban_spans(text: str) -> list[tuple[int, int]]:
    """Find checksum-valid uppercase IBANs, compact or spaced in groups of four."""
    hits: dict[int, list[int]] = {}
    for start in _IBAN_START.finditer(text):
        body = _IBAN_BODY.match(text, start.end())
        if body is None:
            continue
        end = body.end()
        # Work back by group, since a trailing uppercase word can look like a group.
        while end > start.end():
            compact = text[start.start() : end].replace(" ", "")
            if len(compact) < 15:
                break
            if len(compact) <= 34 and 2 <= int(compact[2:4]) <= 98:
                digits = "".join(str(int(c, 36)) for c in compact[4:] + compact[:4])
                if int(digits) % 97 == 1:
                    hits.setdefault(start.start(), []).append(end)
            end = text.rfind(" ", start.end(), end)

    spans: list[tuple[int, int]] = []
    for begin, ends in hits.items():
        # Two accounts may also checksum across their shared separator. Prefer
        # separate complete accounts and ignore matches bridging that boundary.
        if spans and begin < spans[-1][1] and spans[-1][1] + 1 in hits:
            continue
        stop = next((end for end in ends if end + 1 in hits), ends[0])
        spans.append((begin, stop))
    return spans


# Adapted from brand-impersonation-detector, bid/redact.py (Apache-2.0).
# Only extend the range in a named field. Other digit runs can be trace IDs.
# Reject a partial match at a separator inside a longer number.
_NAMED_CARD = re.compile(
    r"""(?<![\w.-])(?P<quote>["']?)(?:(?:credit|debit)[ _-]?)?card(?:[ _-]?number)?"""
    r"""(?P=quote)[ \t]*[:=][ \t]*["']?(?P<number>\d(?:[ -]?\d){12,18})(?!\w|[ -]\d)""",
    re.IGNORECASE,
)


def _valid_card(number: str) -> bool:
    """Check whether a card-shaped match actually checksums as a card.

    Sixteen consecutive digits on their own are not a card number: trace ids,
    order numbers, and ledger sequences share the shape. Redacting those
    rewrites legitimate identifiers in persisted records, which is the same
    false-positive class the credential rules below already avoid.

    The patterns bound the digit count to 16 in free text and 13 to 19
    in explicit card fields.
    """
    digits = re.sub(r"[\s\-]", "", number)
    return luhn_check(digits)


# Patterns whose match needs validating before it is treated as PII.
_PII_VALIDATORS = {"credit_card": _valid_card}

# Credential matches deliberately require either a known prefix/header/block or
# a sensitive field name.  Entropy alone is not a signal: content hashes,
# UUIDs, and base64 payloads are legitimate trace data and must remain stable.
_AUTHORIZATION_PATTERN = re.compile(
    r"((?<![A-Za-z0-9_.-])[\"']?authorization[\"']?\s*:\s*[\"']?[A-Za-z][A-Za-z0-9._~-]*\s+)"
    r"[^\s\"'\\,}]+",
    re.IGNORECASE,
)
_PREFIXED_CREDENTIAL_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})(?![A-Za-z0-9])"
)
_PRIVATE_KEY_PATTERN = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_NAMED_VALUE_PATTERN = re.compile(
    r"(?P<prefix>(?<![A-Za-z0-9_.-])(?P<quote>[\"']?)(?P<name>[A-Za-z_][A-Za-z0-9_.-]*)"
    r"(?P=quote)\s*(?:=|:)\s*[\"']?)(?P<value>[^\s\"',}\]]{16,})(?P<suffix>[\"']?)"
)


# ---------------------------------------------------------------------------
# Core redaction
# ---------------------------------------------------------------------------


def _pii_spans(text: str) -> list[tuple[int, int]]:
    spans = _iban_spans(text)
    for field in _NAMED_CARD.finditer(text):
        if _valid_card(field["number"]):
            spans.append(field.span("number"))
    for label, pattern in _PII_PATTERNS:
        validator = _PII_VALIDATORS.get(label)
        for match in pattern.finditer(text):
            if validator is None or validator(match.group(0)):
                spans.append(match.span())
    return spans


def _mask_spans(text: str, spans: list[tuple[int, int]]) -> str:
    """Mask the union of original spans so a shorter match cannot split a longer one."""
    if not spans:
        return text
    parts: list[str] = []
    cursor = 0
    for begin, end in sorted(spans):
        if begin >= cursor:
            parts.extend((text[cursor:begin], _REDACTED))
        cursor = max(cursor, end)
    parts.append(text[cursor:])
    return "".join(parts)


def redact_pii(text: str) -> str:
    """Replace all PII matches in *text* with ``[REDACTED]``.

    Args:
        text: Arbitrary string that may contain PII.

    Returns:
        Sanitised copy with PII spans replaced.
    """
    return _mask_spans(text, _pii_spans(text))


def _is_sensitive_name(name: str) -> bool:
    """Return whether *name* explicitly denotes credential material."""
    snake_name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    parts = {part for part in re.split(r"[_.-]+", snake_name.casefold()) if part}
    return bool(parts & {"token", "secret", "password", "key"}) or {"api", "key"} <= parts


def _looks_high_entropy(value: str) -> bool:
    """Conservatively identify random-looking assigned credential values."""
    if len(value) < 16 or len(set(value)) < 8:
        return False
    counts = Counter(value)
    entropy = -sum((count / len(value)) * math.log2(count / len(value)) for count in counts.values())
    return entropy >= 3.5


def redact_sensitive_text(text: str) -> str:
    """Redact PII and credential-shaped material from arbitrary text.

    Known credential prefixes, authorization headers, and private-key blocks
    are always removed. Random-looking values are removed only when assigned
    to an explicitly sensitive name, preventing entropy-only false positives
    on hashes, UUIDs, and ordinary base64 trace data.
    """
    spans = _pii_spans(text)
    spans.extend(match.span() for match in _PRIVATE_KEY_PATTERN.finditer(text))
    spans.extend((match.end(1), match.end()) for match in _AUTHORIZATION_PATTERN.finditer(text))
    spans.extend(match.span() for match in _PREFIXED_CREDENTIAL_PATTERN.finditer(text))
    for match in _NAMED_VALUE_PATTERN.finditer(text):
        if _is_sensitive_name(match["name"]) and _looks_high_entropy(match["value"]):
            spans.append(match.span("value"))
    return _mask_spans(text, spans)


def redact_sensitive_bytes(data: bytes) -> bytes:
    """Redact textual credential shapes while preserving non-UTF-8 bytes."""
    text = data.decode("utf-8", errors="surrogateescape")
    return redact_sensitive_text(text).encode("utf-8", errors="surrogateescape")


# ---------------------------------------------------------------------------
# Logging filter
# ---------------------------------------------------------------------------


class PiiRedactingFilter(logging.Filter):
    """Redact recognized sensitive values after log message interpolation."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # A formatter error would print the unredacted arguments.
            message = "[invalid log message]"
        record.msg = redact_sensitive_text(message)
        record.args = ()
        return True


# ---------------------------------------------------------------------------
# Convenience installer
# ---------------------------------------------------------------------------

_FILTER_ATTR = "_bernstein_pii_filter"


def install_pii_filter(
    target: logging.Logger | None = None,
) -> PiiRedactingFilter:
    """Protect *target* and its current handlers (default: root logger).

    A logger filter sees records emitted by that logger. Handler filters also
    see records propagated from children. Call after configuring handlers, or
    call again to protect handlers added since installation.

    Args:
        target: Logger to protect. ``None`` means the root logger.

    Returns:
        The installed (or already-installed) filter instance.
    """
    if target is None:
        target = logging.getLogger()

    pii_filter = getattr(target, _FILTER_ATTR, None)
    if not isinstance(pii_filter, PiiRedactingFilter):
        pii_filter = PiiRedactingFilter()
        setattr(target, _FILTER_ATTR, pii_filter)
    target.addFilter(pii_filter)
    for handler in target.handlers:
        if not any(isinstance(existing, PiiRedactingFilter) for existing in handler.filters):
            handler.addFilter(pii_filter)
    return pii_filter
