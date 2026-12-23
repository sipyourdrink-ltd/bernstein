"""LLM provider key and PEM private-key patterns shared by the secret checks.

Used by the janitor check, the ``pii_scan`` merge gate, the hook redactor and
the compaction gate. Each keeps its own action and its other rules.
"""

from __future__ import annotations

import base64
import re
import string
import sys
from bisect import bisect_left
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

#: Where a key can start: a SEQUENCE or "openssh-key" in base64. Not directly below
#: the first bytes of a longer SEQUENCE: that is a part of a certificate, a request
#: for one or a revocation list, and it can start like a key.
_KEY_START = re.compile(r"(?=((?:M[A-I]|b3)[A-Za-z0-9+/]{10,106}))(?<!MI[GH][A-Za-z0-9+/])")
#: How many characters of a key tell it from other data of the same form. That of
#: RSA-PSS shows only behind the 63 bytes that name the algorithm, and a name there
#: has up to 5 bytes before its first part.
_ENOUGH = 108
#: How the fields of an unencrypted key start: the INTEGER 0 or 1, then a
#: SEQUENCE, INTEGER or OCTET STRING. And the labels of such keys.
_FIELDS: dict[bytes, tuple[str | None, ...]] = {
    bytes((2, 1, version, kind)): labels
    for version in (0, 1)
    for kind, labels in ((0x30, (None,)), (2, ("RSA", "DSA")), (4, ("EC",)))
}
#: What the SEQUENCE names in data that is no key: the field of a curve, PKCS #7 content.
_NO_KEY = (bytes.fromhex("06072a8648ce3d01"), bytes.fromhex("06092a864886f70d0107"))
#: How long the content of a key of version 1 is: that of X25519, Ed25519, X448 or
#: Ed448 with its public key, which has one of two forms.
_WITH_PUBLIC_KEY = (81, 83, 129, 131, 133)
#: The name of an issuer or a subject: a SEQUENCE that opens with a SET. Requests,
#: certificates and revocation lists have it where a key has an OCTET STRING.
_NAME = re.compile(rb"\x30(?:[\0-\x7f]|\x81.|\x82..)\x31", re.DOTALL)
#: What every key in the format of OpenSSH starts with, in base64: "openssh-key-v1", a
#: zero byte and the first three bytes of a length, which are zero too.
_OPENSSH = "b3BlbnNzaC1rZXktdjEAAAAA"
#: What follows in a key, in base64 as well: that length, the name of a cipher that OpenSSH
#: has or had, and the zero bytes of the next length, up to the last whole character. Any
#: name is not enough: that of the type of a public key stands behind a length too.
_CIPHER_NAMES = tuple(
    base64.b64encode(bytes((len(name),)) + name + bytes(3)).decode()[: (len(name) + 4) * 8 // 6]
    for name in (
        *(b"none", b"3des-cbc", b"blowfish-cbc", b"cast128-cbc", b"arcfour", b"arcfour128", b"arcfour256"),
        *(b"aes128-cbc", b"aes192-cbc", b"aes256-cbc", b"rijndael-cbc@lysator.liu.se"),
        *(b"aes128-ctr", b"aes192-ctr", b"aes256-ctr"),
        *(b"aes128-gcm@openssh.com", b"aes256-gcm@openssh.com", b"chacha20-poly1305@openssh.com"),
    )
)
#: Password-based encryption in PKCS #5 and PKCS #12, as object identifiers.
_ENCRYPTION = (bytes.fromhex("06092a864886f70d0105"), bytes.fromhex("060a2a864886f70d010c"))
#: The last field above a key encrypted in the older format, whose base64 is
#: random from its first character.
_CIPHER = re.compile(r"DEK-Info: ?[A-Z0-9-]+,[0-9A-Fa-f]{16,32}")
#: How much base64 a line must show to count as data of a key.
_SHORTEST = 12
_RUN = re.compile(rf"[A-Za-z0-9+/]{{{_SHORTEST},}}")
_KINDS = (string.digits, string.ascii_lowercase, string.ascii_uppercase)
#: A word in a name or a path, such as those of ``docs/v2/EncryptionGuide``.
_NAME_WORD = re.compile(r"[A-Z]?[a-z]{3,}")
#: How much of base64 such words are at most. Of random lines of 64 characters, about
#: one in 30,000 has more, and of those of 16, one in 50.
_MOST_WORDS = 0.6
#: The same for a line above a footer, where a part of a key would stay alone: of random
#: lines of 24 characters, about one in 9,000 has more.
_MOST_WORDS_ABOVE_FOOTER = 0.8
#: More of a key than a sentence shows of its start. A space can stand where a line ended.
_BODY = re.compile(rf"{_RUN.pattern} ?{_RUN.pattern}")

#: A line break, real or written as text in JSON or a shell string.
_BREAK = r"(?:\r?\n|\\+r\\+n|\\+[nr])"
_LINE_BREAK = re.compile(_BREAK)
#: White space, real or written as text.
_SPACE = re.compile(rf"(?:\s|{_BREAK})*+")
_NUMBER = re.compile(r"((?<! ) *+[0-9]+)")
#: A word in the text before a line. One with a number in it can be an ID.
_WORD = re.compile(r"((?<! ) *+[\w-]+)")
#: How far apart a header and a footer can be in one sentence that names both.
_SENTENCE = 1000
#: How many numbers the text before a line of a key can have to be compared with that before the next one.
_MOST_NUMBERS = 1000
#: What is taken for more of a key: base64 with a number in it that is no checksum,
#: or that has padding. A marker can be directly before or after it.
_MORE = re.compile(
    r"(?:(?<![\w+/=-])|(?<=-----))(?:(?!(?:[0-9a-f]+|[0-9A-F]+)(?![\w+/=]))(?=[A-Za-z+/]*[0-9])[A-Za-z0-9+/]{24,}={0,2}"
    r"|(?:[A-Za-z0-9+/]{4})+(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=))(?:(?![\w+/=.$-])|(?=-----))"
)
#: A line of a key: base64 that is no checksum, which has 32 digits or more, and no
#: part of a file name.
_DATA = (
    r"(?!(?:[0-9a-f]{32,}|[0-9A-F]{32,})(?![\w+/]))(?=[A-Za-z0-9+/=]{16})"
    r"([A-Za-z0-9+/]++={0,2}+)(?!\.?[\w/-])"
)
_FIRST_LINE = re.compile(r"[A-Za-z0-9+/]+={0,2}")
_BASE64 = f"{string.ascii_letters}{string.digits}+/"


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


def _is_words(data: str, most: float = _MOST_WORDS) -> bool:
    """Tell whether *data*, which could be base64, is a name or a path instead."""
    return sum(map(len, _NAME_WORD.findall(data))) >= most * len(data)


def _has_more(text: str, left: int, right: int) -> bool:
    """Tell whether ``_MORE`` of a key is between *left* and *right*."""
    return any(
        found[0].endswith("=") or not _is_words(found[0], _MOST_WORDS_ABOVE_FOOTER)
        for found in _MORE.finditer(text, left, right)
    )


def _content(raw: bytes) -> bytes:
    """Return what *raw* shows of the content of the SEQUENCE it starts with, if any."""
    if len(raw) < 2 or raw[0] != 0x30 or raw[1] > 0x83:
        return b""
    return raw[2:] if raw[1] < 0x80 else raw[raw[1] - 0x7E :]


def _size(raw: bytes) -> int:
    """Return how long the content of the SEQUENCE at the start of *raw* is."""
    return raw[1] if raw[1] < 0x80 else int.from_bytes(raw[2 : raw[1] - 0x7E])


def _has_blocks(raw: bytes, algorithm: int) -> bool:
    """Tell whether the SEQUENCE at the start of *raw* has room for whole cipher blocks.

    They are its last field, below the one that names the *algorithm*, which has that
    length. A public RSA key has an odd number of bytes there.
    """
    field = _size(raw) - 2 - algorithm
    return (field - (2 if field < 0x82 else 3 if field < 0x103 else 4)) % 8 == 0


def _is_key(data: str, encrypted: bool, inside: bool = False) -> bool:
    """Tell whether base64 *data*, 12 or more characters, is the start of a private key.

    An unencrypted key is a SEQUENCE of ``_FIELDS``, and where the next one is a
    SEQUENCE too, it opens with the name of the algorithm, and an OCTET STRING is
    below it. The body of a certificate starts in the same way, but has its issuer
    there. An *encrypted* key is a SEQUENCE that opens with the name of the
    encryption. A short line shows only a part of that name, and some public data
    starts with the same part. So ask for an encrypted key only below a header that
    says ``ENCRYPTED``, and look at what else is different. What is not shown counts
    as that of a key, but not *inside* a line, where other data has parts like that.
    """
    if data.startswith(_OPENSSH) or _OPENSSH.startswith(data):
        return not encrypted
    raw = base64.b64decode(data[: len(data) // 4 * 4])
    fields = _content(raw)
    if encrypted:
        if len(fields) < 2 or fields[0] != 0x30:
            return False
        name = fields[2:]
        if _ENCRYPTION[0].startswith(name) and name != _ENCRYPTION[0]:
            return _has_blocks(raw, fields[1])  # the name in a public RSA key starts like this too
        return name.startswith(_ENCRYPTION) or _ENCRYPTION[1].startswith(name)
    if fields[:4] not in _FIELDS:
        return False
    if fields[3] != 0x30:
        return True
    name = _content(fields[3:])
    below = fields[5 + fields[4] :] if len(fields) > 4 and fields[4] < 0x80 else b""
    if below:
        return name[0] == 6 and below[0] == 4
    if inside or (fields[2] == 1 and _size(raw) not in _WITH_PUBLIC_KEY):
        return False
    return not name or (name[0] == 6 and not name.startswith(_NO_KEY))


def _is_inside(text: str, start: int) -> bool:
    """Tell whether *start* is inside a line of base64. A diff or a colour puts less before a line."""
    return start > 3 and not text[start - 4 : start].strip(_BASE64)


def _labels(start: re.Match[str]) -> tuple[str | None, ...]:
    """Return the labels a key can have that starts at *start*, a match of ``_CIPHER`` or of a key."""
    if start.re is _CIPHER:
        return ("RSA", "DSA", "EC")
    raw = base64.b64decode(start[1][: len(start[1]) // 4 * 4])
    return _FIELDS.get(_content(raw)[:4], ("OPENSSH",))


def _data_below(text: str, ciphers: list[re.Match[str]]) -> dict[int, tuple[int, int]]:
    """Return the first data below each of the *ciphers*, by the place of the field.

    A text can show the field without a key. Data is base64 with a digit, a small and
    a capital letter, which a checksum does not have, and is not mostly words, as names
    and paths are. It directly follows the field when all line breaks are lost. A line of
    a key can look like words by chance, so the data starts at the first line that is at
    least as long.
    """
    if not ciphers:
        return {}
    runs: list[tuple[int, int]] = []
    places: dict[int, list[int]] = {}
    for run in _RUN.finditer(text):
        places.setdefault(len(run[0]), []).append(run.start())
        if all(any(char in run[0] for char in kind) for kind in _KINDS) and not _is_words(run[0]):
            runs.append(run.span())
    found: dict[int, tuple[int, int]] = {}
    for cipher in ciphers:
        index = bisect_left(runs, cipher.end() + _SHORTEST, key=lambda run: run[1])
        if index < len(runs):
            left, right = runs[index]
            first = min(_next(starts, cipher.end()) for size, starts in places.items() if size >= right - left)
            found[cipher.start()] = (max(cipher.end(), min(left, first)), right)
    return found


def _next(places: list[int], pos: int) -> int:
    """Return the first of the sorted *places* that is not above *pos*, or one below any text."""
    index = bisect_left(places, pos)
    return places[index] if index < len(places) else sys.maxsize


def _within(places: list[re.Match[str]], pos: int, stop: int) -> Iterator[re.Match[str]]:
    """Yield those of the sorted *places* that are between *pos* and *stop*."""
    index = bisect_left(places, pos, key=lambda place: place.start())
    while index < len(places) and places[index].start() < stop:
        yield places[index]
        index += 1


def _in_one_line(text: str, left: int, right: int) -> bool:
    """Tell whether *right* is on the line of *left*, not far behind it."""
    return 0 <= right - left < _SENTENCE and not _LINE_BREAK.search(text, left, right)


def _footers(text: str, markers: list[re.Match[str]], starts: list[int], fields: list[int]) -> dict[int, re.Match[str]]:
    """Return the footers of the headers in *markers* that have one, by the place of the header.

    All *markers* have the same label, *starts* are the places where a key with that
    label starts, and *fields* those of the encryption fields. A footer belongs to
    the last header above the last start that has no footer yet. When programs that
    print at the same time mix their lines, it can be that of another key, but then a
    start is left, so that the outer header gets the last footer. A message can also
    name a footer in the middle of a key: where more of a key stands above a footer
    that no header is left for, the key before goes on to there.
    """
    found: dict[int, re.Match[str]] = {}
    waiting: list[re.Match[str]] = []
    named: re.Match[str] | None = None  # the last header in a sentence that names both
    free = starts.copy()
    last: re.Match[str] | None = None
    done = 0  # nothing above is more of the last key
    for index, marker in enumerate(markers):
        if marker[1] == "BEGIN":
            waiting.append(marker)
            continue
        right = marker.start()
        start = bisect_left(free, right) - 1
        header = bisect_left(waiting, free[start], key=lambda above: above.start()) - 1 if start >= 0 else -1
        if waiting:
            left = waiting[-1].end()
            above, done = done, max(done, left)
            empty = all(bisect_left(places, left) == bisect_left(places, right) for places in (starts, fields))
            # A sentence that names both, if no footer that ended a key stands between them.
            if empty and above <= left and _in_one_line(text, left, right):
                # It can be the end of a key on one line instead: one that is open, or one that a message
                # in it seemed to end. But then no other footer follows on that line.
                data = _has_more(text, left, right)
                ends = data or not text[left:right].strip() if header >= 0 else data and last is not None
                ends = ends and (header >= 0 or _in_one_line(text, above, left))
                after = markers[index + 1] if index + 1 < len(markers) else None
                if after and after[1] == "END" and not _LINE_BREAK.search(text, marker.end(), after.start()):
                    ends = False
                if not ends:
                    named = waiting.pop()
                    continue
        if header >= 0:
            last = waiting.pop(header)
            del free[start]
        else:
            more = last is not None and _goes_on(text, done, marker)
            behind = named if start >= 0 and named and _in_one_line(text, named.end(), free[start]) else None
            named = None if behind else named
            flat = behind and not _LINE_BREAK.search(text, free[start], right)
            if flat and _BODY.search(text, free[start], right):
                # The lines of the key are one, with a message behind its header.
                last = last if more else behind
                del free[start]
            elif not more:
                done = max(done, right)
                continue
        if last:
            found[last.start()] = marker
        done = marker.end()
    return found


def _line_start(text: str, pos: int, start: int) -> int:
    """Return where the line that *start* is on begins, or *pos*, the end of a header, when that is later.

    It looks for the end of the last ``_BREAK`` from *start* back, as many starts can
    be far below one header.
    """
    left = max(pos, text.rfind("\n", pos, start) + 1)
    for written in (r"\n", r"\r"):
        left = max(left, text.rfind(written, left, start) + 2)
    return left


def _before(part: str) -> str:
    """Return a pattern for a *part* of the text before a line, a word or what is between two.

    A word of digits only can be a number or an ID, so what either can become matches.
    """
    numbers = _NUMBER.split(part)
    same = "".join(" *+[0-9]++" if index % 2 else re.escape(other) for index, other in enumerate(numbers))
    word = part.lstrip(" ")
    if len(numbers) == 1:
        return same
    return rf"(?>{' ' * (len(part) - len(word))}[\w-]{{{len(word)}}}(?![\w-])|{same})"


def _prefix(text: str, pos: int, start: int) -> str:
    """Return a pattern for the text before *start* on its line, but not above *pos*, on another line.

    Each number in that text takes time to compile, so where there are too many, nothing matches.
    """
    before = text[_line_start(text, pos, start) : start]
    return "".join(map(_before, _WORD.split(before))) if len(_NUMBER.findall(before)) <= _MOST_NUMBERS else "(?!)"


def _goes_on(text: str, pos: int, footer: re.Match[str]) -> bool:
    """Tell whether more of a key stands between *pos* and a *footer*.

    The last line of a key can be short and have neither a number nor padding. So a
    line with one word of base64 counts too, when what is around it is the same as
    around the footer.
    """
    right = footer.start()
    if _has_more(text, pos, right):
        return True
    behind = re.escape(text[footer.end() : footer.end() + 1].strip())
    ending = rf"[ \t]*{_BREAK}|{behind}" if behind else rf"[ \t]*{_BREAK}"
    line = re.compile(rf"{_BREAK}{_prefix(text, pos, right)}[A-Za-z0-9+/]+={{0,2}}(?={ending})")
    return line.search(text, pos, right) is not None


def _next_line(text: str, pos: int, start: int, breaks: str = "", data: str = _DATA) -> re.Pattern[str]:
    """Return a pattern for the line below one that has its own text at *start*.

    A diff or a log puts the same before each line, except for the numbers and the
    IDs in it, which are as long. *pos* is where the header ends, *data* what the
    line must have.
    """
    return re.compile(rf"(?:(?:[ \t]*{_BREAK}|[^\n]*+\n){_prefix(text, pos, start)}){breaks}{data}")


def _cut_off(text: str, pos: int, stop: int, start: re.Match[str], cipher: bool) -> list[tuple[int, int]]:
    """Return the lines of a key without a footer, between its header and *stop*.

    They follow each other and are as long as the first one. A shorter one is the last.
    The first is at *start*, or below it when that is the *cipher* field. A page can
    show that field with a word or a path below it, which is no key.
    """
    below = _next_line(text, pos, start.start())
    if cipher:
        # An empty line stands between the fields and the key, unless all breaks are lost.
        first = _next_line(text, pos, start.start(), "{0,2}").match(text, start.end(), stop)
        lines = [first.span(1)] if first else []
    else:
        first = _FIRST_LINE.match(text, start.start(), stop)
        lines = [first.span()] if first else []
    while lines:
        width = lines[0][1] - lines[0][0]
        line = below.match(text, lines[-1][1], stop)
        if line is None or len(line[1]) > width:
            break
        lines.append(line.span(1))
        if len(line[1]) < width:
            break
    return [] if cipher and _is_words("".join(text[left:right] for left, right in lines)) else lines


def _read_on(text: str, pos: int, start: re.Match[str]) -> str:
    """Return the base64 at *start*, below a marker that ends at *pos*, with that of the lines below.

    A line of another length ends the reading: it is the last one of a key or no part of it.
    So does other text between the lines: behind it can be a line of another key.
    """
    data = start[1]
    if len(data) < _ENOUGH:
        left = _line_start(text, pos, start.start())
        word = left + len(text[left : start.start()].rstrip(_BASE64))
        for first in (start.start(), word):
            below, end = _next_line(text, pos, first, data="([A-Za-z0-9+/]++)"), start.end(1)
            while len(data) < _ENOUGH and (line := below.match(text, end)) and len(line[1]) == start.end(1) - first:
                data, end = data + line[1], line.end()
            if data != start[1]:
                break
    return data


def _is_key_below(text: str, pos: int, start: re.Match[str], encrypted: bool) -> bool:
    """Tell whether the base64 at *start*, below a header that ends at *pos*, is a private key.

    Short lines are read together, which is safe only where no footer is missing a key.
    What seems to start within a line can be the public key in a request for a certificate.
    """
    return _is_key(_read_on(text, pos, start), encrypted, _is_inside(text, start.start()))


def _is_public_below(text: str, pos: int, start: re.Match[str]) -> bool:
    """Tell whether the short line at *start*, below a marker that ends at *pos*, is of a public file.

    Its first line can be the same as that of a key. A footer below would then take all
    with it, so read on, but ask for what no key has: a name below the algorithm, or an
    algorithm of ``_NO_KEY``. The lines of two keys that are mixed show neither.
    """
    if len(start[1]) >= _ENOUGH:
        return False
    fields = _content(base64.b64decode(start[1][: len(start[1]) // 4 * 4]))
    if fields[:4] not in _FIELDS or fields[3] != 0x30:
        return False
    data = _read_on(text, pos, start)
    fields = _content(base64.b64decode(data[: len(data) // 4 * 4]))
    if len(fields) < 5 or fields[4] >= 0x80:
        return False
    return fields[5:].startswith(_NO_KEY) or _NAME.match(fields, 5 + fields[4]) is not None


def _named_only(text: str, starts: list[re.Match[str]]) -> set[int]:
    """Return the places of those *starts* that show ``_OPENSSH`` or a part of it, with what follows nowhere below.

    That is in every key of this format, so it is no secret, and a page about the
    format can show it. The next line of a key goes on with the rest and a cipher, of
    which so much is compared that it makes ``_SHORTEST`` characters with the rest.
    """
    alone: set[int] = set()
    rests: dict[str, list[int]] = {}
    for start in starts:
        shown = start[1]
        if _OPENSSH.startswith(shown):
            if shown not in rests:
                rest = _OPENSSH[len(shown) :]
                names = "|".join(name[: _SHORTEST - len(rest)] for name in _CIPHER_NAMES)
                below = re.finditer(rf"(?<!{shown})(?={rest}(?:{names}))", text)
                rests[shown] = [found.start() for found in below]
            if _next(rests[shown], start.end(1)) == sys.maxsize:
                alone.add(start.start())
    return alone


def private_keys(text: str) -> Iterator[PrivateKey]:
    """Yield every PEM private-key header in *text* with the key below it.

    With its own footer, all between the two is taken as the key, so text that a log
    puts between its lines goes too. Two keys that were printed at the same time
    overlap. A key without a footer ends at the next header or footer.
    """
    markers = list(_MARKER.finditer(text))
    if not markers:
        return
    # The text is read once, not again below each header.
    ciphers = list(_CIPHER.finditer(text))
    candidates = list(_KEY_START.finditer(text))
    alone = _named_only(text, candidates)
    keys = {
        encrypted: [
            found
            for found in candidates
            if found.start() not in alone and _is_key(found[1], encrypted, _is_inside(text, found.start()))
        ]
        for encrypted in (False, True)
    }
    if any(marker[1] == "END" for marker in markers):
        ends = [0, *(marker.end() for marker in markers)]
        keys[False] = [
            found
            for found in keys[False]
            if not _is_public_below(text, ends[bisect_left(ends, found.start() + 1) - 1], found)
        ]
    own: dict[str | None, list[re.Match[str]]] = {}
    for marker in markers:
        own.setdefault(marker[2], []).append(marker)
    starts: dict[str | None, list[int]] = {label: [] for label in own}
    starts["ENCRYPTED"] = [found.start() for found in keys[True]]
    data = _data_below(text, ciphers)
    edges: dict[tuple[str, str | None], list[int]] = {(edge, label): [] for edge in ("BEGIN", "END") for label in own}
    for marker in markers:
        edges[marker[1], marker[2]].append(marker.start())
    headers = [marker for marker in markers if marker[1] == "BEGIN"]
    begun: dict[str | None, list[re.Match[str]]] = {label: [] for label in own}
    end = 0
    for found in sorted((*ciphers, *keys[False]), key=lambda found: found.start()):
        if found.start() < end:
            continue  # a key can have another one inside, such as that of a curve in PKCS #8
        word = _FIRST_LINE.match(text, found.start())
        end = word.end() if word else end
        above = bisect_left(headers, found.start(), key=lambda header: header.start()) - 1
        # Some files have the wrong label, so that of the header above counts too.
        for label in {*_labels(found), headers[above][2] if above >= 0 else None} - {"ENCRYPTED"}:
            if label in own:
                begun[label].append(found)
    for label, matches in begun.items():
        places = [found.start() for found in matches]
        for found, place in zip(matches, places, strict=True):
            if found.re is _CIPHER:
                # A field that was only shown has no header above it, no data below it, or that of a key
                # with a header of its own. Other data below it counts, even past a footer.
                header = _next(edges["BEGIN", label], _next(edges["END", label], place))
                shown = place not in data or _next(places, header) < data[place][1]
                if shown or _next(edges["BEGIN", label], 0) > place:
                    continue
                place = data[place][0]
            starts[label].append(place)
    footers: dict[int, re.Match[str]] = {}
    for label, marked in own.items():
        footers |= _footers(text, marked, sorted(starts[label]), [cipher.start() for cipher in ciphers])
    for index, marker in enumerate(markers):
        if marker[1] == "END":
            continue
        label, header = marker[2] or "", marker.span()
        footer = footers.get(header[0])
        if footer:
            yield PrivateKey(label, header, True, True, [(header[0], footer.end())])
            continue
        encrypted = label == "ENCRYPTED"
        stop = markers[index + 1].start() if index + 1 < len(markers) else len(text)
        cipher = next(_within(ciphers, header[1], stop), None)
        start = cipher or next(
            (
                found
                for found in _within(keys[encrypted], header[1], stop)
                if _is_key_below(text, header[1], found, encrypted)
            ),
            None,
        )
        lines = _cut_off(text, header[1], stop, start, cipher is not None) if start else []
        spans = [header]
        for line in lines:
            if _SPACE.fullmatch(text, spans[-1][1], line[0]):
                spans[-1] = (spans[-1][0], line[1])
            else:
                spans.append(line)
        yield PrivateKey(label, header, bool(lines), False, spans)
