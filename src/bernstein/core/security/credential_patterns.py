"""LLM provider key and PEM private-key patterns shared by the secret checks.

Used by the janitor check, the ``pii_scan`` merge gate, the hook redactor and
the compaction gate. Each keeps its own action and its other rules.
"""

from __future__ import annotations

import re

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


def _key(prefix: str) -> re.Pattern[str]:
    """Compile a key with a fixed *prefix* that starts a token.

    ``task-ant-...`` is therefore not one. The body needs a digit and a capital
    letter: generated keys have both, branch names and placeholders such as
    ``sk-ant-api03-your-key-goes-here`` rarely do. The lookaheads are bounded so
    that a long run of prefixes is still scanned in linear time.
    """
    mixed = r"(?=[a-z0-9_-]{0,120}[A-Z])(?=[A-Za-z_-]{0,120}[0-9])"
    return re.compile(prefix + _not_after("A-Za-z0-9", prefix) + mixed + r"[A-Za-z0-9_-]{20,}")


ANTHROPIC_KEY = _key("sk-ant-")
OPENAI_PROJECT_KEY = _key("sk-proj-")

#: A PEM private-key header, with or without a label such as ``RSA``.
PEM_HEADER = r"-----BEGIN\s+(?:[A-Z0-9]+\s+)?PRIVATE\s+KEY-----"
_PEM_FOOTER = r"-----END\s+(?:[A-Z0-9]+\s+)?PRIVATE\s+KEY-----"

#: Everything up to the footer, but never past the next header: without that
#: stop, many headers and no footer would take quadratic time.
_THROUGH_FOOTER = rf"(?s:(?:(?!-----BEGIN).)*?){_PEM_FOOTER}"

_B64 = "[A-Za-z0-9+/]"

#: A line break, real or written as text in JSON or a shell string.
_BREAK = r"(?:\\+[rn]|[\r\n])"

#: How the base64 of a private key starts, ``.`` being any base64 character. An
#: unencrypted key is a SEQUENCE that opens with the INTEGER 0 or 1, an encrypted
#: one a SEQUENCE that opens with a SEQUENCE and an OBJECT IDENTIFIER; the three
#: forms of each are the encodings of its length. The last one is "openssh-key".
_KEY_STARTS = (
    "M [A-H] [AEIMQUYcgkosw048] C A Q [AE]",
    "M I [E-H] . A g E [AB]",
    "M I [I-L] . . [AQgw] I B A [ADQT]",
    "M [A-H] [AEIMQUYcgkosw048] w . [AQgw] Y [JK]",
    "M I [E-H] . M [A-H] [AEIMQUYcgkosw048] G",
    "M I [I-L] . . [DTjz] [AB] . B g",
    "b 3 B l b n N z a C 1 r Z X k",
)

#: The start of a key and 20 more characters. A header is often named in text,
#: so what follows it has to be a key before anything else is removed or
#: refused. Parsers accept lines of any width: one may end at any point here.
_WRAP = rf"(?:{_BREAK}[ \t]*)*"
_KEY_START = "|".join(_WRAP.join(start.replace(".", _B64).split()) for start in _KEY_STARTS)
_KEY = rf"(?:{_KEY_START})(?:{_WRAP}{_B64}){{20}}"

#: What may stand between a header and its key: line breaks, quotes, log or diff
#: prefixes.
_GAP = r"(?s:(?:(?!-----).){0,160}?)" + _not_after("A-Za-z0-9/")

#: A header without a label, counted only when a key follows it. The compaction
#: gate refuses its whole input on a header without a footer, so text that
#: merely names the header must not match.
UNLABELLED_KEY = rf"-----BEGIN\s+PRIVATE\s+KEY-----(?={_GAP}{_KEY})"
UNLABELLED_KEY_BLOCK = UNLABELLED_KEY + _THROUGH_FOOTER

_LINE = rf"(?P<line>{_B64}+={{0,2}})"

#: *lead* is what stands between two lines: the lines after the first one are
#: found by it.
_FIRST_LINE = re.compile(rf"(?P<lead>{_GAP})(?={_KEY}){_LINE}")

#: The fields above a key encrypted in the older format. Its base64 is random
#: from the first character, so they are what tells it from other text.
_FIELDS = re.compile(rf"(?P<lead>{_GAP})Proc-Type: ?4,ENCRYPTED{_GAP}DEK-Info: ?[A-Z0-9-]+,[0-9A-Fa-f]+")
_RANDOM_LINE = rf"(?={_B64}{{4}}(?:{_WRAP}{_B64}){{26}}){_LINE}"

#: A hex digest is made of base64 characters too, but is no line of a key.
_NO_DIGEST = rf"(?!(?=[A-Fa-f]*[0-9])(?:[0-9a-f]+|[0-9A-F]+)(?!{_B64}|=))"

#: The last line of a key that is cut off, when it is shorter than the others:
#: upper case, lower case and a digit, and nothing after it but the end of the
#: line, of a string or of the shortened output.
_LAST_LINE = (
    r"(?=[a-z0-9+/]*[A-Z])(?=[A-Z0-9+/]*[a-z])(?=[A-Za-z+/]*[0-9])"
    rf"{_B64}{{16,}}={{0,2}}(?=[ \t]*(?:\\*[\"']|{_BREAK}|\.\.\.|…|\Z))"
)


def _like(text: str) -> str:
    """Return a pattern for *text* with any other numbers, padded or not.

    A number never gives digits back: a prefix of many numbers above one long
    number could otherwise be split in exponentially many ways.
    """
    return re.sub(r"(?:\\ )*[0-9]+", " *+[0-9]++", re.escape(text))


def _key_end(text: str, pos: int) -> int:
    """Return where the key below the header that ends at *pos* stops.

    That is *pos* when no key follows, and the end of the footer when there is
    one. A key that is cut off goes on while the lines have the length and the
    log or diff prefix of its first line, so the text below it is kept.
    """
    fields = _FIELDS.match(text, pos)
    first = fields or _FIRST_LINE.match(text, pos)
    if first is None:
        return pos
    lead = first["lead"]
    # The prefix of a line, such as the "+" of a diff: that is base64 as well.
    prefix = _like(re.split(_BREAK, lead)[-1])
    if fields is not None:
        first = re.compile(f"{_GAP}{prefix}{_RANDOM_LINE}").match(text, fields.end())
        if first is None:
            return pos
    footer = re.compile(_THROUGH_FOOTER).match(text, first.end())
    if footer is not None:
        return footer.end()
    width = len(first["line"])
    if width < 16:
        return first.end()
    between = rf"(?:{_like(lead)}|{_BREAK}+{prefix})"
    rest = re.compile(rf"(?:{between}{_NO_DIGEST}{_B64}{{{width}}}(?!{_B64}))*(?:{between}{_LAST_LINE})?")
    more = rest.match(text, first.end())
    return more.end() if more is not None else first.end()


def redact_private_keys(text: str, replacement: str) -> str:
    """Replace every PEM private key in *text*, cut off or not.

    A header that no key follows is replaced alone.
    """
    parts: list[str] = []
    pos = 0
    for header in re.finditer(PEM_HEADER, text):
        parts += [text[pos : header.start()], replacement]
        pos = _key_end(text, header.end())
    return "".join(parts) + text[pos:]
