"""LLM provider key and PEM private-key patterns shared by the secret checks.

Used by the janitor check, the ``pii_scan`` merge gate, the secret-leak
guardrail, the hook redactor and the compaction gate. Each keeps its own
action and its other rules; only these formats have one definition.
"""

from __future__ import annotations

import re


def _key(prefix: str) -> re.Pattern[str]:
    r"""Compile a key with a fixed *prefix* that starts a token.

    ``task-ant-...`` is therefore not one. A literal ``\n``, ``\r`` or ``\t``
    escape also ends a token, as before a key in a JSON string. The literal
    prefix leads the pattern so the regex engine can skip to it.
    """
    start = rf"(?:(?<![A-Za-z0-9]{prefix})|(?<=\\[nrt]{prefix}))"
    return re.compile(prefix + start + r"[A-Za-z0-9_-]{20,}")


ANTHROPIC_KEY = _key("sk-ant-")
OPENAI_PROJECT_KEY = _key("sk-proj-")

_LABELLED = r"-----BEGIN\s+(?:[A-Z0-9]+\s+){1,3}PRIVATE\s+KEY"
_PLAIN_HEADER = r"-----BEGIN\s+PRIVATE\s+KEY-----"

#: A PEM private-key header, with or without an algorithm label.
PEM_HEADER = rf"(?:{_LABELLED}-----|{_PLAIN_HEADER})"

PEM_FOOTER = r"-----END\s+(?:[A-Z0-9]+\s+){0,3}PRIVATE\s+KEY(?:\s+BLOCK)?-----"

#: For the compaction gate, which refuses its whole input on a header without
#: a footer. It also reads PGP ``BLOCK`` headers. The plain header counts only
#: when key material follows it, so text that merely names it is still allowed.
PEM_HEADER_WITH_KEY = (
    rf"(?:{_LABELLED}(?:\s+BLOCK)?-----|{_PLAIN_HEADER}(?=(?s:(?:(?!-----).){{0,80}}?)[A-Za-z0-9+/]{{32}}))"
)

#: The span a redactor removes: header through footer. Without a footer (cut
#: off output) it is the header and the base64 lines that follow it.
PEM_PRIVATE_KEY = re.compile(
    rf"{PEM_HEADER}(?:(?:(?!-----BEGIN).)*?{PEM_FOOTER}|(?:(?:\\[rn]|\s)+[A-Za-z0-9+/=]{{16,}})*)",
    re.DOTALL,
)
