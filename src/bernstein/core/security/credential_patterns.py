"""LLM provider key and PEM private-key patterns shared by the secret checks.

Used by the janitor check, the ``pii_scan`` merge gate, the hook redactor and
the compaction gate. Each keeps its own action and its other rules.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Iterator

#: Ends of the escape sequences that finish with a letter or digit: ``\n`` and
#: ``\x3d`` as literal text, ``%3D``, ``=3D``, and the terminal codes for colour
#: and erase-line. What follows one starts a new token. Each has a fixed width,
#: as a lookbehind needs.
_ESCAPES = (
    r"\\[abefnrtv0]",
    r"\\x[0-9A-Fa-f]{2}",
    r"\\u[0-9A-Fa-f]{4}",
    r"[%=][0-9A-Fa-f]{2}",
    r"[\[0-9;][mK]",
)


def _not_after(chars: str, read: str = "") -> str:
    """Return a check that no character of *chars* comes before the token.

    The end of an escape sequence does not count. *read* is the literal text
    already matched: a pattern that starts with it lets the regex engine skip
    to each occurrence.
    """
    escapes = "".join(rf"|(?<={escape}{read})" for escape in _ESCAPES)
    return rf"(?:(?<![{chars}]{read}){escapes})"


#: A letter next to a digit: every fourth pair of neighbours in a generated key.
_JOIN = r"(?:[A-Za-z](?=[0-9])|[0-9](?=[A-Za-z]))"


def _key(prefix: str) -> re.Pattern[str]:
    """Compile a key with a fixed *prefix* that starts a token.

    ``task-ant-...`` is therefore not one. The body has 40 or more characters,
    with a capital letter and four places where a letter meets a digit. Branch
    names such as ``sk-proj-2026-RotateSigningKeyNow`` and placeholders such as
    ``sk-ant-api03-your-key-goes-here`` have fewer. The lookaheads are bounded
    so that a long run of prefixes is still scanned in linear time; 1 key in
    340 has more than 40 characters between two such places, so 80 are allowed.
    """
    body = "[A-Za-z0-9_-]"
    mixed = rf"(?=[a-z0-9_-]{{0,120}}[A-Z])(?=(?:(?:(?!{_JOIN}){body}){{0,80}}+{_JOIN}){{4}})"
    return re.compile(prefix + _not_after("A-Za-z0-9", prefix) + mixed + body + "{40,}")


ANTHROPIC_KEY = _key("sk-ant-")
OPENAI_PROJECT_KEY = _key("sk-proj-")

#: A PEM private-key header, with or without a label such as ``RSA``.
PEM_HEADER = r"-----BEGIN\s+(?:[A-Z0-9]+\s+)?PRIVATE\s+KEY-----"
#: The header without a label.
PLAIN_PEM_HEADER = r"-----BEGIN\s+PRIVATE\s+KEY-----"

#: Everything up to the footer, but never past the next header: without that
#: stop, many headers and no footer would take quadratic time.
_THROUGH_FOOTER = re.compile(r"(?s:(?:(?!-----BEGIN).)*?)-----END\s+(?:[A-Z0-9]+\s+)?PRIVATE\s+KEY-----")

#: How the base64 of a private key starts, ``.`` being any base64 character. An
#: unencrypted key is a SEQUENCE that opens with the INTEGER 0 or 1, an encrypted
#: one a SEQUENCE that opens with a SEQUENCE and an OBJECT IDENTIFIER; the three
#: forms of each are the encodings of its length. The last one is "openssh-key".
_KEY_STARTS = (
    "M[A-H][AEIMQUYcgkosw048]CAQ[AE]",
    "MI[E-H].AgE[AB]",
    "MI[I-L]..[AQgw]IBA[ADQT]",
    "M[A-H][AEIMQUYcgkosw048]w.[AQgw]Y[JK]",
    "MI[E-H].M[A-H][AEIMQUYcgkosw048]G",
    "MI[I-L]..[DTjz][AB].Bg",
    "b3BlbnNzaC1rZXk",
)
_B64 = "[A-Za-z0-9+/]"

#: The start of a key and 16 more characters. A header is often named in text,
#: so what follows it has to be a key before anything else is removed or refused.
_KEY = re.compile(f"(?:{'|'.join(_KEY_STARTS).replace('.', _B64)}){_B64}{{16}}")

#: How far below its header a key may start: line breaks, quotes, log or diff
#: prefixes stand between them.
_REACH = 160
_FIRST_LINE = re.compile(_not_after("A-Za-z0-9/") + "(?=M[A-I]|b3)")

#: The fields above a key encrypted in the older format. Its base64 is random
#: from the first character, so they are what tells it from other text.
_FIELDS = re.compile(
    rf"(?s:(?P<lead>(?:(?!-----).){{0,{_REACH}}}?)Proc-Type: ?4,ENCRYPTED(?:(?!-----).){{0,{_REACH}}}?)"
    r"DEK-Info: ?[A-Z0-9-]+,[0-9A-Fa-f]+"
)

#: A line break, real or written as text in JSON or a shell string.
_BREAK = r"(?:(?:\\+r|\r)?(?:\\+n|\n)|\\+r|\r)"
_LINE_BREAK = re.compile(rf"[ \t]*{_BREAK}")
_LINE = re.compile(rf"{_B64}+={{0,2}}")
#: What follows a whole line: its end, that of a string or that of the output.
_LINE_END = re.compile(rf"[ \t]*(?:{_BREAK}|\\*[\"']|\.\.\.|…|[\[<]|\Z)")
_NUMBER = re.compile(r"( *[0-9]+)")

#: Text that can have the length of a key line by chance: a digest or one word.
_WORD_OR_DIGEST = re.compile(r"[A-Z]?[a-z]{,24}|[A-Z]{,24}|(?=[A-Fa-f]*[0-9])(?:[0-9a-f]+|[0-9A-F]+)")

#: What random text has and a name rarely does: a change between lower case, upper
#: case and digits that starts no word, and the rare letters.
_ODD = re.compile(r"(?<=[a-z])(?=[A-Z0-9])|(?<=[A-Z])(?=[0-9])|(?<=[0-9])(?=[A-Za-z])|[+JKQVXZjkqvxz]")
#: What names mostly consist of: the common letters, and digits in a row.
_USUAL = re.compile(r"[AEHINORSTaehinorst]|(?<=[0-9])[0-9]")


def _randomness(text: str) -> float:
    """Tell a piece of base64 from a name such as ``DocumentationReference2026``.

    Base64 of a key gives 4.7 on average and names give less than 0. Of 16
    random characters 1 text in 45 is below 1, of 40 characters 1 in 4,000.
    """
    return (10 * len(_ODD.findall(text)) - 5 * len(_USUAL.findall(text))) / len(text)


def _after(text: str, pos: int, lead: str) -> int | None:
    """Return where *lead* ends when it stands at *pos*, whatever the numbers in it."""
    for index, piece in enumerate(_NUMBER.split(lead)):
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


def _lines(text: str, start: int, lead: str) -> Iterator[re.Match[str]]:
    """Yield the lines of base64 from *start* on.

    *lead* is what stands between the header and the first line. The same stands
    between two lines, or a line break and the prefix a log or a diff adds.
    """
    around = _LINE_BREAK.split(lead)
    suffix, prefix = around[0], around[-1]
    line = _LINE.match(text, start)
    while line is not None:
        yield line
        line_break = _LINE_BREAK.match(text, line.end())
        places = [_after(text, line.end(), lead), line_break and _after(text, line_break.end(), prefix)]
        line = next((found for place in places if place and (found := _LINE.match(text, place))), None)
        if line is None or _LINE_END.match(text, line.end()):
            continue
        # A table or a terminal colour also ends each line with the same text.
        if not suffix or _after(text, line.end(), suffix) is None:
            return


def _first_lines(text: str, pos: int) -> Iterator[tuple[int, str, bool]]:
    """Yield where a key below the header that ends at *pos* can start.

    With each place comes what stands above it, and whether the fields of the
    older encrypted format do.
    """
    fields = _FIELDS.match(text, pos)
    if fields is not None:
        prefix = _LINE_BREAK.split(fields["lead"])[-1]
        for line_break in _LINE_BREAK.finditer(text, fields.end(), fields.end() + _REACH):
            start = _after(text, line_break.end(), prefix)
            if start is not None:
                yield start, fields["lead"], True
        return
    dashes = text.find("-----", pos, pos + _REACH)
    for first in _FIRST_LINE.finditer(text, pos, pos + _REACH if dashes < 0 else dashes):
        yield first.start(), text[pos : first.start()], False


def _key_end(text: str, pos: int) -> tuple[int, bool]:
    """Return where the key below the header that ends at *pos* stops, and whether it is whole.

    That is *pos* when no key follows. A key that is cut off goes on while the
    lines have the width of its first one or look random, so other text is kept.
    """
    for start, lead, encrypted in _first_lines(text, pos):
        lines = _lines(text, start, lead)
        data, end, width = "", start, 0
        for line in lines:
            width = width or len(line[0])
            if len(line[0]) != width:
                break
            data, end = data + line[0], line.end()
            if len(data) >= 40 or _KEY.match(data):
                break
        if not _KEY.match(data) and not (encrypted and len(data) >= 30 and _randomness(data) > 0):
            continue
        footer = _THROUGH_FOOTER.match(text, end)
        if footer is not None:
            return footer.end(), True
        for line in lines:
            size = len(line[0])
            if _WORD_OR_DIGEST.fullmatch(line[0]) or size > width:
                break
            if size < width and (size < 16 or _randomness(line[0]) < 1):
                break
            end = line.end()
        return end, False
    return pos, False


class PrivateKey(NamedTuple):
    """A private key in a text, or a header that no key follows."""

    start: int
    header_end: int
    #: Equal to *header_end* when no key follows.
    end: int
    #: Whether the footer is there.
    whole: bool


def private_keys(text: str, header: str = PEM_HEADER) -> Iterator[PrivateKey]:
    """Yield every PEM private key in *text*, cut off or not."""
    for match in re.finditer(header, text):
        yield PrivateKey(*match.span(), *_key_end(text, match.end()))
