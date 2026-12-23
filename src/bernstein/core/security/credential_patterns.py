"""LLM provider key and PEM private-key patterns shared by the secret checks.

Used by the janitor check, the ``pii_scan`` merge gate, the hook redactor and
the compaction gate. Each keeps its own action and its other rules.
"""

from __future__ import annotations

import base64
import re
from itertools import islice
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
#: The header without a label.
PLAIN_PEM_HEADER = r"-----BEGIN\s+PRIVATE\s+KEY-----"

_B64 = "[A-Za-z0-9+/]"
#: A line of base64, or the footer below the last one.
_LINE = re.compile(rf"{_B64}+={{0,2}}|={{1,2}}|-----END\s+(?:[A-Z0-9]+\s+)?PRIVATE\s+KEY-----")

#: How many characters show whether base64 is a key: 18 bytes.
_START = 24
#: How many show how long it is: an OpenSSH key tells that below its public part.
_HEAD = 8192
_WHOLE_START = re.compile(f"{_B64}{{{_START}}}")
#: How the fields of an unencrypted key start: the INTEGER 0 or 1, then a
#: SEQUENCE, INTEGER or OCTET STRING.
_FIELDS = tuple(bytes((2, 1, version, kind)) for version in (0, 1) for kind in (0x30, 2, 4))
#: Password-based encryption in PKCS #5 and PKCS #12, as object identifiers.
_ENCRYPTION = (bytes.fromhex("06092a864886f70d0105"), bytes.fromhex("060a2a864886f70d010c"))

#: Ends of the escape sequences that finish with a letter or digit: ``\n`` and
#: ``\x3d`` as literal text, ``%3D``, ``=3D``, and the terminal codes for colour
#: and erase-line. What follows one starts a new token.
_ESCAPES = (
    r"\\[abefnrtv0]",
    r"\\x[0-9A-Fa-f]{2}",
    r"\\u[0-9A-Fa-f]{4}",
    r"[%=][0-9A-Fa-f]{2}",
    r"[\[0-9;][mK]",
)


def _not_after(chars: str, read: str = "") -> str:
    """Return a check that no character of *chars* comes before the token.

    The end of an escape sequence does not count. *read* stands for what the
    pattern has already matched.
    """
    return rf"(?:(?<![{chars}]{read}){''.join(f'|(?<={escape}{read})' for escape in _ESCAPES)})"


#: Where a key can start: a SEQUENCE or "openssh-key" in base64. The letters come
#: first so that the regex engine can skip to them.
_FIRST_LINE = re.compile("(?:M[A-I]|b3)" + _not_after("A-Za-z0-9/", ".."))
#: A key in lines shorter than ``_START`` has to start this close to its header.
_NARROW_REACH = 160

#: The fields above a key encrypted in the older format.
_ENCRYPTED = re.compile(r"Proc-Type: ?4,ENCRYPTED")
_CIPHER = re.compile(r"DEK-Info: ?[A-Z0-9-]+,[0-9A-Fa-f]{1,32}")

#: A line break, real or written as text in JSON or a shell string.
_BREAK = r"(?:(?:(?<!\\)\\+r|\r)?(?:(?<!\\)\\+n|\n)|(?<!\\)\\+r|\r)"
_LINE_BREAK = re.compile(rf"[ \t]*{_BREAK}")
#: What follows a whole line: its end, that of a string or that of the output.
_LINE_END = re.compile(rf"[ \t]*(?:{_BREAK}|\\*[\"']|\.\.\.|…|[\[<]|\Z)|-----")
_NUMBER = re.compile(r"((?<! ) *[0-9]+)")
#: White space, real or written as text.
_SPACE = re.compile(rf"(?:\s|{_BREAK})*+")

_DIGEST = re.compile(r"(?=[A-Fa-f]*[0-9])(?:[0-9a-f]+|[0-9A-F]+)")
#: What random text has and a name rarely does: a change between lower case, upper
#: case and digits that starts no word, and the rare letters.
_ODD = re.compile(r"(?<=[a-z])(?=[A-Z0-9])|(?<=[A-Z])(?=[0-9])|(?<=[0-9])(?=[A-Za-z])|[+JKQVXZjkqvxz]")
#: What names mostly consist of: the common letters, digits in a row, and words.
_USUAL = re.compile(r"[aehinorst]|(?<=[0-9])[0-9]")
_WORDS = re.compile(r"[A-Za-z][a-z]{2,}|(?:(?!AA)[A-Z]){5,}|[0-9]{3,}")

#: Base64 with other text around it, and how far below the last line of a cut-off
#: key it can still be the next one.
_TOKEN = re.compile(rf"{_not_after('A-Za-z0-9_+/=.-')}{_B64}++={{0,2}}+(?![\w+/=-])", re.ASCII)
_REACH = 1000


def _is_key(data: str) -> bool:
    """Tell whether base64 *data* is the start of a private key.

    An unencrypted key is a SEQUENCE of ``_FIELDS``. An encrypted one is a SEQUENCE
    that opens with the name of the encryption. Certificates and public keys are
    neither.
    """
    if not _WHOLE_START.match(data):
        return False
    raw = base64.b64decode(data[:_START])
    fields = raw[2:] if raw[1] < 0x80 else raw[raw[1] - 0x7E :]
    return raw.startswith(b"openssh-key-v1") or fields.startswith(_FIELDS) or fields.startswith(_ENCRYPTION, 2)


def _key_size(data: str) -> int:
    """Return how many bits the key that starts with base64 *data* has, 0 if *data* does not tell."""
    if not _is_key(data):
        return 0
    raw = base64.b64decode(data[: len(data) // 4 * 4])
    if raw[0] == 0x30:
        extra = max(raw[1] - 0x80, 0)
        return 8 * (2 + extra + (int.from_bytes(raw[2 : 2 + extra]) if extra else raw[1]))
    end = len(b"openssh-key-v1\0")
    # The cipher, how its key is made and with what, the public key below the number
    # of keys, and the private key. The length stands before each of them.
    for skip in (0, 0, 0, 4, 0):
        length = raw[end + skip : end + skip + 4]
        if len(length) < 4:
            return 0
        end += skip + 4 + int.from_bytes(length)
    return 8 * end


def _bits(line: str) -> int:
    """Return how many bits a line of base64 adds: six for each character, and two less for each ``=``."""
    return 6 * len(line) - 8 * line.count("=")


def _is_random(line: str, width: int) -> bool:
    """Tell a line of a key, whose lines have *width* characters, from other text.

    Of random lines of 64 characters, 1 in 4,000 is taken for a name such as
    ``DocumentationReference2026``. A shorter line needs a clearer difference.
    """
    size = len(line)
    if size > width or size < min(width, _START) or _DIGEST.fullmatch(line):
        return False
    usual = len(_USUAL.findall(line)) + sum(map(len, _WORDS.findall(line)))
    limit = min(size / 15 - 4.5, -0.25)
    return (10 * len(_ODD.findall(line)) - 5 * usual) / size >= (limit if size == width else max(limit, -1))


class _Around(NamedTuple):
    """What can stand between two lines of a key, split at its numbers."""

    #: All that is between the header and the first line.
    between: list[str]
    #: What ends a line, and what starts one.
    suffix: list[str]
    prefix: list[str]


def _around(lead: str) -> _Around:
    """Split *lead*, the text between the header and the first line."""
    parts = re.split(_BREAK, lead)
    return _Around(*(_NUMBER.split(part) for part in (lead, parts[0].rstrip(" \t"), parts[-1])))


def _after(text: str, pos: int, pieces: list[str]) -> int | None:
    """Return where *pieces* end when they stand at *pos*, whatever the numbers in them."""
    for index, piece in enumerate(pieces):
        if index % 2:
            number = _NUMBER.match(text, pos)
            if number is None:
                return None
            pos = number.end()
        elif text.startswith(piece, pos):
            pos += len(piece)
        else:
            return None
    return pos


def _lines(text: str, start: int, around: _Around) -> Iterator[re.Match[str]]:
    """Yield the lines of base64 from *start* on, and the footer if they reach it.

    Between two lines stands the same as between the header and the first one, or a
    line break and the prefix a log or a diff adds.
    """
    line = _LINE.match(text, start)
    while line is not None:
        yield line
        if line[0].startswith("-"):
            return
        end = line.end()
        line_break = _LINE_BREAK.match(text, end)
        places = [end, _after(text, end, around.between)]
        if line_break:
            places.append(_after(text, line_break.end(), around.prefix))
        line = next((found for place in places if place and (found := _LINE.match(text, place))), None)
        if line is None or line[0].startswith("-") or _LINE_END.match(text, line.end()):
            continue
        # A table or a terminal colour also ends each line with the same text.
        if around.suffix == [""] or _after(text, line.end(), around.suffix) is None:
            return


def _joined(text: str, start: int, around: _Around, size: int) -> str:
    """Return the first *size* characters of base64 from *start* on, without the line breaks."""
    data = ""
    for line in _lines(text, start, around):
        data += line[0]
        if len(data) >= size:
            break
    return data[:size]


def _first_line(text: str, pos: int, stop: int) -> tuple[int, _Around] | None:
    """Find the key below the header that ends at *pos*, and what stands between its lines."""
    encrypted = _ENCRYPTED.search(text, pos, stop)
    cipher = encrypted and _CIPHER.search(text, encrypted.end(), stop)
    if encrypted and cipher:
        around = _around(text[pos : encrypted.start()])
        breaks = [found.end() for found in islice(re.compile(_BREAK).finditer(text, cipher.end(), stop), 6)]
        # The base64 is random from its first character: only the fields tell what it is.
        for start in (*(_after(text, end, around.prefix) for end in breaks), cipher.end()):
            data = _joined(text, start, around, 40) if start else ""
            if start and len(data) >= 30 and _is_random(data, len(data)):
                return start, around
        return None
    for first in _FIRST_LINE.finditer(text, pos, stop):
        start = first.start()
        near = start - pos <= _NARROW_REACH
        if _is_key(text[start : start + _START]) or (
            near and _is_key(_joined(text, start, _around(text[pos:start]), _START))
        ):
            return start, _around(text[pos:start])
    return None


def _without_rest(lines: list[re.Match[str]]) -> list[re.Match[str]]:
    """Return *lines*, all that is above a footer, up to the last one of the key."""
    head = "".join(line[0] for line in islice(lines, _HEAD))[:_HEAD]
    total = _key_size(head)
    # The older encrypted format does not tell its length, but it has whole blocks of 8 bytes.
    blocks = not _is_key(head)
    size, end = 0, len(lines)
    for count, line in enumerate(lines, 1):
        size += _bits(line[0])
        if size == total:
            return lines[:count]
        if blocks and size % 64 == 0:
            end = count
    return lines[:end]


def _cut_off(text: str, start: int, around: _Around, stop: int) -> list[re.Match[str]]:
    """Return the lines from *start* on that look like a key, when other text or the end comes before the footer."""
    kept: list[re.Match[str]] = []
    head = ""
    size = total = width = 0

    def expected(line: re.Match[str]) -> int:
        """Return the length of a line in the place of *line*: right above the footer it is the last, of any length."""
        last = any(below.start() == stop for below in islice(_lines(text, line.start(), around), 1, 2))
        return len(line[0]) if last else width

    while True:
        doubtful: list[re.Match[str]] = []
        seen = size
        for index, line in enumerate(_lines(text, start, around)):
            if line[0].startswith("-"):
                return [*kept, *doubtful, line]
            if kept and size == total:
                return kept
            width = width or len(line[0])
            seen += _bits(line[0])
            doubtful.append(line)
            # Every key of a kind starts the same way, so its first lines need not look random.
            known = index == 0 or size < 6 * _START or seen == total
            if known or _is_random(line[0], expected(line)):
                kept += doubtful
                head = (head + "".join(part[0] for part in doubtful))[:_HEAD]
                doubtful = []
                size = seen
                total = total or _key_size(head)
            elif len(line[0]) != width:
                break
        if size == total:
            return kept
        # Other text can stand between two lines, for example in the log of several services.
        for line in _TOKEN.finditer(text, kept[-1].end(), stop):
            if line.start() > kept[-1].end() + _REACH:
                return kept
            if _is_random(line[0], len(line[0])) and len(line[0]) == expected(line):
                start = line.start()
                break
        else:
            return kept


class PrivateKey(NamedTuple):
    """A private key in a text, or a header that no key follows."""

    start: int
    header_end: int
    #: Equal to *header_end* when no key follows.
    end: int
    #: Whether its lines reach the footer.
    whole: bool
    #: The header, the lines of the key and the footer, joined where only white
    #: space stands between them.
    spans: list[tuple[int, int]]


def private_keys(text: str, header: str = PEM_HEADER) -> Iterator[PrivateKey]:
    """Yield every PEM private key in *text*, cut off or not."""
    for match in re.finditer(header, text):
        dashes = text.find("-----", match.end())
        stop = len(text) if dashes < 0 else dashes
        first = _first_line(text, match.end(), stop)
        lines = list(_lines(text, *first)) if first else []
        whole = bool(lines) and lines[-1][0].split()[1:] == match[0].split()[1:]
        if whole:
            lines = [*_without_rest(lines[:-1]), lines[-1]]
        elif first:
            lines = _cut_off(text, *first, stop)
        spans = [match.span()]
        for line in lines:
            if _SPACE.fullmatch(text, spans[-1][1], line.start()):
                spans[-1] = (spans[-1][0], line.end())
            else:
                spans.append(line.span())
        yield PrivateKey(match.start(), match.end(), spans[-1][1], whole, spans)
