"""LLM provider key and PEM private-key patterns shared by the secret checks.

Used by the janitor check, the ``pii_scan`` merge gate, the hook redactor and
the compaction gate. Each keeps its own action and its other rules.
"""

from __future__ import annotations

import base64
import re
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Iterator

#: The exact shapes, as gitleaks and trufflehog have them: 93 characters and
#: ``AA`` after the kind of an Anthropic key, and ``OpenAI`` in base64 in the
#: middle of an OpenAI key. Branch names and placeholders have neither. That is
#: enough to find a key with other text directly before or after it.
ANTHROPIC_KEY = re.compile(r"sk-ant-[a-z]+[0-9]{2}-[A-Za-z0-9_-]{93}AA")
#: The known lengths come first, so that text directly behind such a key stays.
OPENAI_PROJECT_KEY = re.compile(
    r"sk-proj-(?:{0}{{74}}T3BlbkFJ{0}{{74}}|{0}{{58}}T3BlbkFJ{0}{{58}}|{0}{{20}}T3BlbkFJ{0}{{20}}"
    r"|{0}{{20,100}}?T3BlbkFJ{0}{{20,}})".format("[A-Za-z0-9_-]")
)

#: A PEM private-key header, with or without a label such as ``RSA``.
PEM_HEADER = r"-----BEGIN\s+(?:[A-Z0-9]+\s+)?PRIVATE\s+KEY-----"

_MARKER = re.compile(r"-----(BEGIN|END)\s+(?:([A-Z0-9]+)\s+)?PRIVATE\s+KEY-----")

#: Where a key can start: a SEQUENCE or "openssh-key" in base64. 12 characters
#: tell whether it is one, 24 tell an encrypted key from a public one.
_KEY_START = re.compile(r"(?=((?:M[A-I]|b3)[A-Za-z0-9+/]{10,22}))")
#: How the fields of an unencrypted key start: the INTEGER 0 or 1, then a
#: SEQUENCE, INTEGER or OCTET STRING.
_FIELDS = tuple(bytes((2, 1, version, kind)) for version in (0, 1) for kind in (0x30, 2, 4))
#: Password-based encryption in PKCS #5 and PKCS #12, as object identifiers.
_ENCRYPTION = (bytes.fromhex("06092a864886f70d0105"), bytes.fromhex("060a2a864886f70d010c"))
#: The last field above a key encrypted in the older format, whose base64 is
#: random from its first character.
_CIPHER = re.compile(r"DEK-Info: ?[A-Z0-9-]+,[0-9A-Fa-f]{16,32}")

#: A line break, real or written as text in JSON or a shell string.
_BREAK = r"(?:\r?\n|\\+r\\+n|\\+[nr])"
_LINE_BREAK = re.compile(_BREAK)
#: White space, real or written as text.
_SPACE = re.compile(rf"(?:\s|{_BREAK})*+")
_NUMBER = re.compile(r"( *[0-9]+)")
#: A line of a key: base64 that is no checksum and no part of a file name.
_DATA = (
    r"(?!(?:[0-9a-f]+|[0-9A-F]+)(?![\w+/]))(?=[A-Za-z0-9+/=]{16})"
    r"([A-Za-z0-9+/]++={0,2}+)(?!\.?[\w/-])"
)
_FIRST_LINE = re.compile(r"[A-Za-z0-9+/]+={0,2}")


class PrivateKey(NamedTuple):
    """A PEM private-key header in a text, and the key below it if there is one."""

    #: Such as ``RSA``, or empty.
    label: str
    header: tuple[int, int]
    #: Whether a key is below the header.
    found: bool
    #: Whether its footer is there too.
    whole: bool
    #: What to hide: all from the header to the footer. Without a footer, the
    #: header and the lines of the key.
    spans: list[tuple[int, int]]


def _is_key(data: str) -> bool:
    """Tell whether base64 *data*, 12 to 24 characters, is the start of a private key.

    An unencrypted key is a SEQUENCE of ``_FIELDS``. An encrypted one is a SEQUENCE
    that opens with the name of the encryption. Certificates and public keys are
    neither.
    """
    raw = base64.b64decode(data[: len(data) // 4 * 4])
    if raw.startswith(b"openssh-k"):
        return True
    if raw[0] != 0x30 or raw[1] > 0x83:
        return False
    fields = raw[2:] if raw[1] < 0x80 else raw[raw[1] - 0x7E :]
    name = fields[2:]
    return fields.startswith(_FIELDS) or (
        fields[0] == 0x30 and any(name.startswith(oid) or oid.startswith(name) for oid in _ENCRYPTION)
    )


def _key_start(text: str, pos: int, stop: int) -> int | None:
    """Return where the base64 of a key starts between *pos* and *stop*."""
    return next((m.start() for m in _KEY_START.finditer(text, pos, stop) if _is_key(m[1])), None)


def _next_line(text: str, pos: int, start: int, breaks: str = "") -> re.Pattern[str]:
    """Return a pattern for the line below one that has its own text at *start*.

    A diff or a log puts the same before each line, except for the numbers in it.
    *pos* is where the header ends.
    """
    left = max([pos, *(found.end() for found in _LINE_BREAK.finditer(text, pos, start))])
    parts = _NUMBER.split(text[left:start])
    prefix = "".join(" *+[0-9]++" if index % 2 else re.escape(part) for index, part in enumerate(parts))
    return re.compile(rf"(?:(?:[ \t]*{_BREAK}|[^\n]*+\n){prefix}){breaks}{_DATA}")


def _cut_off(text: str, pos: int, stop: int) -> list[tuple[int, int]]:
    """Return the lines of a key without a footer, between its header and *stop*.

    They follow each other and are as long as the first one. A shorter one is the last.
    """
    cipher = _CIPHER.search(text, pos, stop)
    if cipher:
        # An empty line stands between the fields and the key.
        below = _next_line(text, pos, cipher.start())
        first = _next_line(text, pos, cipher.start(), "{1,2}").match(text, cipher.end(), stop)
        lines = [first.span(1)] if first else []
    else:
        start = _key_start(text, pos, stop)
        if start is None:
            return []
        below = _next_line(text, pos, start)
        first = _FIRST_LINE.match(text, start, stop)
        lines = [first.span()] if first else []
    while lines:
        width = lines[0][1] - lines[0][0]
        line = below.match(text, lines[-1][1], stop)
        if line is None or len(line[1]) > width:
            break
        lines.append(line.span(1))
        if len(line[1]) < width:
            break
    return lines


def private_keys(text: str) -> Iterator[PrivateKey]:
    """Yield every PEM private-key header in *text* with the key below it.

    A key ends at the next header or footer. With its own footer, all between the
    two is taken as the key, so text that a log puts between its lines goes too.
    """
    markers = list(_MARKER.finditer(text))
    for index, marker in enumerate(markers):
        if marker[1] == "END":
            continue
        label, header = marker[2] or "", marker.span()
        below = markers[index + 1] if index + 1 < len(markers) else None
        stop = below.start() if below else len(text)
        if (
            below
            and below[1] == "END"
            and below[2] == marker[2]
            and (_CIPHER.search(text, header[1], stop) or _key_start(text, header[1], stop) is not None)
        ):
            yield PrivateKey(label, header, True, True, [(header[0], below.end())])
            continue
        lines = _cut_off(text, header[1], stop)
        spans = [header]
        for start, end in lines:
            if _SPACE.fullmatch(text, spans[-1][1], start):
                spans[-1] = (spans[-1][0], end)
            else:
                spans.append((start, end))
        yield PrivateKey(label, header, bool(lines), False, spans)
