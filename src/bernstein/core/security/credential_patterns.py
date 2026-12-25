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
from functools import cached_property
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Iterator

#: The fixed parts of the published formats, as gitleaks has them: 93 characters and
#: ``AA`` after the kind of an Anthropic key, and ``OpenAI`` in base64 in the
#: middle of an OpenAI key. Branch names and placeholders have neither. That is
#: enough to find a key with other text directly before or after it.
ANTHROPIC_KEY = re.compile(r"sk-ant-[a-z]+[0-9]{2}-[A-Za-z0-9_-]{93}AA")
#: Only the known lengths: with any length, text such as ``_backup`` behind a key would
#: be taken for more of it. Both parts of a key are as long. Behind two of 58 characters,
#: 16 or more can still be the rest of one of 74, so all goes up to the end of the word,
#: or to the next key: reading a row of keys to its end from each takes quadratic time.
#: It is the group ``rest``, since it can as well be a name or another secret.
OPENAI_PROJECT_KEY = re.compile(
    r"sk-proj-(?:{0}{{74}}T3BlbkFJ(?:{0}{{74}}|{0}{{58}})"
    r"|{0}{{58}}T3BlbkFJ{0}{{58}}(?P<rest>(?:(?!sk-proj-){0}){{16,}}+)?"
    r"|{0}{{20}}T3BlbkFJ{0}{{20}})".format("[A-Za-z0-9_-]")
)

#: The two patterns of provider keys. Use ``key_matches``: keys can overlap.
PROVIDER_KEYS = (ANTHROPIC_KEY, OPENAI_PROJECT_KEY)

#: A PEM private-key header, with or without a label such as ``RSA``.
PEM_HEADER = r"-----BEGIN\s+(?:[A-Z0-9]+\s+)?PRIVATE\s+KEY-----"

_MARKER = re.compile(r"-----(BEGIN|END)\s+(?:([A-Z0-9]+)\s+)?PRIVATE\s+KEY-----")
#: The last line of a PEM block that is no private key.
_PUBLIC_END = re.compile(r"-----END (?![A-Z0-9 ]*PRIVATE)[A-Z0-9 ]+-----")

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

#: A line break, real or written as text in JSON or a shell string. A written one is read
#: from its first backslash: from each of a long run of them takes quadratic time.
_BREAK = r"(?:\r?\n|(?<!\\)(?:\\+r\\+n|\\+[nr]))"
_LINE_BREAK = re.compile(_BREAK)
#: Other ends of a line, those of ``str.splitlines``. A run of carriage returns is one
#: match: read again from each of them, a long one takes quadratic time.
_OTHER_BREAK = re.compile(r"(?:\r(?!\n)|[\v\f\x1c-\x1e\x85\u2028\u2029])(?:\r++\n?)?")
#: "/", "+", "=" and an end of a line as an encoder of JSON can write them, once or several times.
_ESCAPED = re.compile(r"(?<!\\)\\++(?:/|u(?:00(?:2[BbFf]|3[Dd]|0[AaDd]|85)|202[89]))")
#: White space, real or written as text.
_SPACE = re.compile(rf"(?:\s|{_BREAK})*+")
_NUMBER = re.compile(r"((?<! ) *+[0-9]+)")
#: A word in the text before a line. One with a number in it can be an ID.
_WORD = re.compile(r"((?<! ) *+[\w-]+)")
#: How far apart a header and a footer can be in one sentence that names both.
_SENTENCE = 1000
#: How far above a footer a short last line of a key is looked for behind another marker.
_NEAR = 1000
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
#: How many characters of base64 between a header and its footer are a key. A key
#: that says it is short needs half of its own length: its last line can look like a
#: digest, which does not count.
_EVIDENCE = 100
#: Below the field of an encrypted key in the older format, which does not say its
#: length: a full line. Of a key on P-256 without its public part no more counts, as
#: its second and last line has the shape of a digest.
_EVIDENCE_BELOW_FIELD = 64
#: Padded data below such a field that is no longer than a SHA-256 digest counts as
#: one. An encrypted key on a 112-bit curve without its public part is as long, and
#: the two cannot be told apart.
_DIGEST_AT_MOST = 44
#: The length and the padding of an MD5, SHA-1, SHA-256 and SHA-512 digest in base64.
_DIGESTS = {(24, 2), (28, 1), (44, 1), (88, 2)}
#: What names the base64 behind it as public: a digest, or an SSH public key.
_PUBLIC_NAME = re.compile(r"(?:(?i:sha(?:1|256|384|512))[-:]|(?:ssh-(?:ed25519|rsa)|ecdsa-sha2-nistp[0-9]{3}) )$")


def key_matches(text: str, patterns: tuple[re.Pattern[str], ...] = PROVIDER_KEYS) -> Iterator[re.Match[str]]:
    """Yield every match of the key *patterns* in *text*, also one that starts inside another.

    All checks take their keys from the text as it came: with one key replaced, the
    one that overlaps it is no longer found.
    """
    for pattern in patterns:
        match = pattern.search(text)
        while match:
            yield match
            match = pattern.search(text, match.start() + 1)


def key_end(match: re.Match[str]) -> int:
    """Return where the key of a *match* of ``PROVIDER_KEYS`` ends, without what can be other text."""
    rest = match.start("rest") if "rest" in match.re.groupindex else -1
    return match.end() if rest < 0 else rest


def replaced(text: str, spans: list[tuple[int, int]], mark: str) -> str:
    """Return *text* with *mark* for each of the *spans*, and one for those that overlap."""
    parts: list[str] = []
    pos = 0
    for start, end in sorted(spans):
        if start >= pos:
            parts += [text[pos:start], mark]
        pos = max(pos, end)
    return "".join(parts) + text[pos:]


class PrivateKey(NamedTuple):
    """A PEM private-key header in a text, and the key below it if there is one."""

    #: Such as ``RSA``, or empty.
    label: str
    header: tuple[int, int]
    #: Whether a key is below the header, or the header is of one printed at the same
    #: time as that of a block (see ``_beside``).
    found: bool
    #: Whether all from the header to its footer is the key.
    whole: bool
    #: Whether it has a footer at all, also one with too little of a key above it, or
    #: none when that is the next marker.
    closed: bool
    #: What to hide: all of a whole key. Otherwise the header and the lines of
    #: the key.
    spans: list[tuple[int, int]]
    #: Where the first key or encryption field below the header starts, also one
    #: behind another marker or with too little of it to be found. ``sys.maxsize``
    #: without one.
    first_below: int


def _is_words(data: str, most: float = _MOST_WORDS) -> bool:
    """Tell whether *data*, which could be base64, is a name or a path instead."""
    return sum(map(len, _NAME_WORD.findall(data))) >= most * len(data)


def _is_more(data: str) -> bool:
    """Tell whether *data*, a match of ``_MORE``, is no name or path."""
    return data.endswith("=") or not _is_words(data, _MOST_WORDS_ABOVE_FOOTER)


def _has_more(text: str, left: int, right: int) -> bool:
    """Tell whether ``_MORE`` of a key is between *left* and *right*."""
    return any(_is_more(found[0]) for found in _MORE.finditer(text, left, right))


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
        return name[:1] == b"\6" and below[0] == 4
    if inside or (fields[2] == 1 and _size(raw) not in _WITH_PUBLIC_KEY):
        return False
    return not name or (name[:1] == b"\6" and not name.startswith(_NO_KEY))


def _is_inside(text: str, start: int) -> bool:
    """Tell whether *start* is inside a line of base64. A diff or a colour puts less before a line."""
    return start > 3 and not text[start - 4 : start].strip(_BASE64)


def _labels(start: re.Match[str]) -> tuple[str | None, ...]:
    """Return the labels a key can have that starts at *start*, a match of ``_CIPHER`` or of a key."""
    if start.re is _CIPHER:
        return ("RSA", "DSA", "EC")
    raw = base64.b64decode(start[1][: len(start[1]) // 4 * 4])
    return _FIELDS.get(_content(raw)[:4], ("OPENSSH",))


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


def _footers(
    text: str, markers: list[re.Match[str]], starts: list[int], fields: list[int], rest: _Rest
) -> dict[int, re.Match[str]]:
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
            more = last is not None and rest.goes_on(done, marker)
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


def _is_public(text: str, left: int, right: int) -> bool:
    """Tell whether the run of base64 from *left* to *right* is a digest, a checksum or a public key."""
    data = text[left:right]
    if not data.strip(string.digits + "abcdef") or not data.strip(string.digits + "ABCDEF"):
        return True
    padding = len(text[right : right + 2]) - len(text[right : right + 2].lstrip("="))
    return (len(data) + padding, padding) in _DIGESTS or _PUBLIC_NAME.search(text, max(0, left - 20), left) is not None


def _evidence(text: str, starts: list[re.Match[str]]) -> tuple[list[int], list[int]]:
    """Return the places of the runs that can be data of a key, and how many characters are above each.

    Words and public data are left out. A short key has the length of a digest, so a
    run where a key starts counts. The data directly below the field of an encrypted
    key counts when it looks like words, as a random line can.
    """
    keys = {start.start() for start in starts if start.re is not _CIPHER}
    fields = [start.end() for start in starts if start.re is _CIPHER]
    below = {_SPACE.match(text, end).end() for end in fields}  # type: ignore[union-attr]
    places: list[int] = []
    above = [0]
    for run in _RUN.finditer(text):
        left, right = run.span()
        # The letter of a line break that is written as text is no data.
        left += text[left - 1 : left] == "\\" and text[left] in "nr"
        # Without line breaks, the data follows the digits of its field.
        field = bisect_left(fields, right) - 1
        left = max(left, fields[field]) if field >= 0 else left
        if right - left < _SHORTEST:
            continue
        words = left not in below and _is_words(text[left:right])
        # The start of every OpenSSH key is no secret, so it shows nothing.
        if words or _OPENSSH.startswith(text[left:right]):
            continue
        if left in keys or not _is_public(text, left, right):
            places.append(left)
            above.append(above[-1] + right - left)
    return places, above


def _enough(first: re.Match[str] | None) -> int:
    """Return how much base64 a key has that starts at *first*, a match of ``_CIPHER`` or of a key."""
    if first is None:
        return _EVIDENCE
    if first.re is _CIPHER:
        return _EVIDENCE_BELOW_FIELD
    raw = base64.b64decode(first[1][: len(first[1]) // 4 * 4])
    if raw[0] != 0x30:
        return _EVIDENCE  # "openssh-key", which does not say its length
    length = (2 + max(0, raw[1] - 0x80) + _size(raw) + 2) // 3 * 4
    return min(_EVIDENCE, length // 2)


def _with_key(
    headers: list[re.Match[str]],
    footers: dict[int, re.Match[str]],
    starts: list[re.Match[str]],
    evidence: tuple[list[int], list[int]],
) -> set[int]:
    """Return the places of those *headers* that have a key between them and their footer.

    Text can name a header and a footer and have only a short part of a key between
    them, or none. The sorted *starts* are where a key can start. A key with a header
    and a footer of its own inside counts, but not alone: a header with no data and
    no encryption field outside that key only encloses it. Two keys whose lines are
    mixed can have all of the outer one inside: then more than one key starts there,
    or the outer one has its field between the two headers.
    """
    places, above = evidence

    def data_in(left: int, right: int) -> int:
        return above[bisect_left(places, right)] - above[bisect_left(places, left)]

    fields = [start for start in starts if start.re is _CIPHER]
    at = [start.start() for start in starts]
    found: set[int] = set()
    # Of a pair: the place of its header, where its footer is, the data of the keys in
    # it, and whether two keys start in it.
    inner: list[tuple[int, int, int, bool]] = []
    pairs = [(header, footers[header.start()]) for header in headers if header.start() in footers]
    for header, footer in sorted(pairs, key=lambda pair: pair[1].start()):
        left, right = header.end(), footer.start()
        data = data_in(left, right)
        nested, first, mixed, counted = 0, right, False, right
        while inner and inner[-1][0] > header.start():
            place, end, size, two = inner.pop()
            # Two pairs in it can overlap, and what they share counts once.
            nested += max(0, size - data_in(min(end, max(place, counted)), end))
            if size:
                first, counted = place, min(counted, place)
            mixed = mixed or two
        own = data > nested or mixed or next(_within(fields, left, first), None) is not None
        low, high = bisect_left(at, left), bisect_left(at, right)
        if own and data >= _enough(starts[low] if low < high else None):
            found.add(header.start())
            nested = data
        inner.append((header.start(), right, nested, low < high and at[low] < at[high - 1]))
    return found


def _line_start(text: str, pos: int, start: int) -> int:
    """Return where the line that *start* is on begins, or *pos*, the end of a header, when that is later.

    It looks for the end of the last ``_BREAK`` from *start* back, as many starts can
    be far below one header.
    """
    left = max(pos, text.rfind("\n", pos, start) + 1)
    for written in (r"\n", r"\r"):
        if (found := text.rfind(written, left, start)) >= 0:
            left = found + 2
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


def _like(part: str, room: int) -> str:
    """Return a pattern for a *part* of a line that another line can have too.

    *room* is how many characters the text has where that line can be. A number can
    be as short as one digit there, and all else is as long. A *part* that is longer
    matches nothing, and a pattern of megabytes takes many seconds to compile. So
    does one with many numbers: where there are too many, nothing matches.
    """
    numbers = _NUMBER.findall(part)
    least = len(part) - sum(map(len, numbers)) + len(numbers)
    return "(?!)" if least > room or len(numbers) > _MOST_NUMBERS else "".join(map(_before, _WORD.split(part)))


def _prefix(text: str, pos: int, start: int, above: bool = False) -> str:
    """Return a pattern for the text before *start* on its line, but not above *pos*, on another line.

    That line is below *start*, or *above* its line and below *pos*.
    """
    left = _line_start(text, pos, start)
    return _like(text[left:start], left - pos if above else len(text) - start)


def _own_line(text: str, pos: int, marker: re.Match[str], stop: int) -> tuple[int, str, str, int] | None:
    """Return the line of a *marker* between *pos* and *stop*, the markers around it.

    That is where the line starts, what is before and behind the marker on it and
    where it ends, or ``None`` when the next marker is on it too.
    """
    start = _line_start(text, pos, marker.start())
    found = _LINE_BREAK.search(text, marker.end(), stop)
    if not found and stop < len(text):
        return None
    end = found.start() if found else stop
    return start, text[start : marker.start()], text[marker.end() : end].rstrip(), end


def _beside(text: str, markers: list[re.Match[str]], footers: dict[int, re.Match[str]]) -> dict[int, int]:
    """Return the places of the headers of keys printed at the same time as that of a block.

    Such a header has no footer of its own, stands on its own line like the header of
    the block, and is inside that block or directly before it. With each comes the
    place of the header of the block.
    """
    ends = [0, *(marker.end() for marker in markers)]
    stops = [*(marker.start() for marker in markers), len(text)]
    lines = [
        _own_line(text, ends[index], marker, stops[index + 1]) if marker[1] == "BEGIN" else None
        for index, marker in enumerate(markers)
    ]

    def alike(one: tuple[int, str, str, int], other: tuple[int, str, str, int]) -> bool:
        parts = zip(one[1:3], other[1:3], strict=True)
        return all(re.fullmatch(_like(part, len(same)), same) for part, same in parts)

    under: dict[int, int] = {}  # by the index of a header: that of the block directly below it
    for index in range(len(markers) - 2, -1, -1):
        below = index + 1 if markers[index + 1].start() in footers else under.get(index + 1)
        line, after = lines[index], lines[index + 1]
        if below is None or markers[index].start() in footers or line is None or after is None:
            continue
        if _SPACE.fullmatch(text, line[3], after[0]) and alike(line, after):
            under[index] = below
    found: dict[int, int] = {}
    around: list[int] = []  # the blocks that are open, by the index of their header
    for index, marker in enumerate(markers):
        line = lines[index]
        if line is None:
            continue
        while around and footers[markers[around[-1]].start()].start() < marker.start():
            around.pop()
        if marker.start() in footers:
            around.append(index)
        elif index in under:
            found[marker.start()] = markers[under[index]].start()
        elif around and (block := lines[around[-1]]) and alike(line, block):
            found[marker.start()] = markers[around[-1]].start()
    return found


class _Rest:
    """Tells whether a key goes on below a footer. The *text* is read once for all labels."""

    def __init__(self, text: str, markers: list[re.Match[str]]) -> None:
        self._text = text
        self._markers = [marker.end() for marker in markers]

    @cached_property
    def _more(self) -> list[int]:
        """Where more of a key stands, on any line."""
        return [found.start() for found in _MORE.finditer(self._text) if _is_more(found[0])]

    @cached_property
    def _public(self) -> list[int]:
        """Where the certificates and the public keys end."""
        return [block.end() for block in _PUBLIC_END.finditer(self._text)]

    def goes_on(self, pos: int, footer: re.Match[str]) -> bool:
        """Tell whether more of a key stands between *pos* and a *footer*.

        The last line of a key can be short and have neither a number nor padding. So a
        line with one word of base64 counts too, when what is around it is the same as
        around the footer.
        """
        text, right = self._text, footer.start()
        # A certificate or a public key that ends in between is no part of the key.
        public = bisect_left(self._public, right + 1)
        pos = max(pos, self._public[public - 1]) if public else pos
        if _next(self._more, pos) < right:
            return True
        behind = re.escape(text[footer.end() : footer.end() + 1].strip())
        ending = rf"[ \t]*{_BREAK}|{behind}" if behind else rf"[ \t]*{_BREAK}"
        line = re.compile(rf"{_BREAK}{_prefix(text, pos, right, above=True)}[A-Za-z0-9+/]+={{0,2}}(?={ending})")
        # Each footer has its own such line. When each reads far up, that takes quadratic time.
        above = bisect_left(self._markers, right + 1)
        left = max(pos, self._markers[above - 1]) if above and right - pos > _NEAR else pos
        return line.search(text, left, right) is not None


def _next_line(text: str, pos: int, start: int, breaks: str = "", data: str = _DATA) -> re.Pattern[str]:
    """Return a pattern for the line below one that has its own text at *start*.

    A diff or a log puts the same before each line, except for the numbers and the
    IDs in it, which are as long. *pos* is where the header ends, *data* what the
    line must have.
    """
    return re.compile(rf"(?:(?:[ \t]*{_BREAK}|[^\n]*+\n){_prefix(text, pos, start)}){breaks}{data}")


def _lines_below(
    text: str, below: re.Pattern[str], left: int, stop: int, first: tuple[int, int]
) -> list[tuple[int, int]]:
    """Return the lines from *left* on that match *below* and are as long as the *first*, and a shorter last one."""
    width = first[1] - first[0]
    lines: list[tuple[int, int]] = []
    while (line := below.match(text, left, stop)) and len(line[1]) <= width:
        lines.append(line.span(1))
        left = line.end(1)
        if len(line[1]) < width:
            break
    return lines


def _cut_off(text: str, pos: int, stop: int, start: re.Match[str], cipher: bool) -> list[tuple[int, int]]:
    """Return the lines of a key without a footer, between its header and *stop*.

    They follow each other and are as long as the first one. A shorter one is the last.
    The first is at *start*, or below it when that is the *cipher* field. A page can
    show that field with a word, a path or a checksum below it, which is no key. Nor
    is the fixed text that every OpenSSH key starts with, or a part of it.
    """
    below = _next_line(text, pos, start.start())
    if cipher:
        # An empty line stands between the fields and the key, unless all breaks are lost.
        # The header of another PEM block, such as a certificate, ends the search.
        other = text.find("-----BEGIN ", start.end(), stop)
        first = _next_line(text, pos, start.start(), "{0,2}").match(text, start.end(), stop if other < 0 else other)
        lines = [first.span(1)] if first else []
    else:
        first = _FIRST_LINE.match(text, start.start(), stop)
        lines = [first.span()] if first else []
    if lines:
        lines += _lines_below(text, below, lines[0][1], stop, lines[0])
    data = "".join(text[left:right] for left, right in lines)
    digest = data.endswith("=") and len(data) <= _DIGEST_AT_MOST
    return [] if _OPENSSH.startswith(data) or (cipher and (digest or _is_words(data))) else lines


def _above_footer(text: str, pos: int, start: int, first: int, last: int, footer: int) -> list[tuple[int, int]]:
    """Return the line directly above a *footer*, if it is data like the *first* characters of the key.

    A preview or a search can show only the ends of a key file. *start* is where its
    first line shows the key, *last* where the lines from there on end.
    """
    line = rf"{_BREAK}{_prefix(text, pos, start)}{_DATA}[ \t]*{_BREAK}\Z"
    found = re.compile(line).search(text, last, _line_start(text, pos, footer))
    if not found or len(found[1]) > first or _is_words(found[1], _MOST_WORDS_ABOVE_FOOTER):
        return []
    return [found.span(1)]


def _read_on(text: str, pos: int, stop: int, start: re.Match[str]) -> str:
    """Return the base64 at *start*, between *pos*, where a marker ends, and *stop*, with that of the lines below.

    A line of another length ends the reading: it is the last one of a key or no part of it.
    So does other text between the lines: behind it can be a line of another key.
    """
    data = start[1]
    if len(data) < _ENOUGH:
        left = _line_start(text, pos, start.start())
        word = left + len(text[left : start.start()].rstrip(_BASE64))
        for first in (start.start(), word):
            below, end = _next_line(text, pos, first, data="([A-Za-z0-9+/]++)"), start.end(1)
            width = end - first
            while len(data) < _ENOUGH and (line := below.match(text, end, stop)) and len(line[1]) == width:
                data, end = data + line[1], line.end()
            if data != start[1]:
                break
    return data


def _is_key_below(text: str, pos: int, stop: int, start: re.Match[str], encrypted: bool) -> bool:
    """Tell whether the base64 at *start*, below a header that ends at *pos*, is a private key.

    Short lines are read together, which is safe only where no footer is missing a key.
    What seems to start within a line can be the public key in a request for a certificate.
    """
    return _is_key(_read_on(text, pos, stop, start), encrypted, _is_inside(text, start.start()))


def _is_public_below(text: str, pos: int, stop: int, start: re.Match[str]) -> bool:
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
    data = _read_on(text, pos, stop, start)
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


def _first_in_line(text: str, starts: list[re.Match[str]]) -> dict[int, int]:
    """Return the places of those sorted *starts* that are in the first word on their line that has one.

    A line of a key has its base64 in one word, so only from there the lines below are
    read. With each place comes one above it from which its line starts no higher. Without
    the two, a long line or text with many starts takes quadratic time.
    """
    first: dict[int, int] = {}
    above = left = end = 0
    for start in starts:
        place = start.start()
        if not first or _LINE_BREAK.search(text, above, place):
            word = _FIRST_LINE.match(text, place)
            left, end = above, word.end() if word else place
        if place < end:
            first[place] = left
        above = place
    return first


def private_keys(text: str) -> Iterator[PrivateKey]:
    """Yield every PEM private-key header in *text* with the key below it.

    With its own footer and enough base64 for a key between the two, all of that is
    taken as the key, so text that a log puts between its lines goes too. Two keys
    that were printed at the same time overlap. Any other header counts as one
    without a footer: its key ends at the next header or footer, or goes on below
    the footer when that is of another key. Such a header on its own line, laid out
    like that of a block, inside the block or directly before it is of another key,
    also without a line below it.
    """
    if not _MARKER.search(text):
        return
    # An encoder of JSON can write "/" as "\/", which breaks the base64 and the length of a line.
    parts: list[str] = []
    places: list[int] = []  # of the escaped characters, without the escapes
    moved = [0]  # how much longer the text is up to there
    pos = 0
    for escape in _ESCAPED.finditer(text):
        parts += [text[pos : escape.start()], "/" if escape[0][-1] == "/" else chr(int(escape[0][-4:], 16))]
        pos = escape.end()
        places.append(escape.start() - moved[-1])
        moved.append(moved[-1] + len(escape[0]) - 1)
    if not places:
        yield from _private_keys(text)
        return

    def written(span: tuple[int, int]) -> tuple[int, int]:
        left, right = span
        return left + moved[bisect_left(places, left)], right + moved[bisect_left(places, right)]

    for key in _private_keys("".join(parts) + text[pos:]):
        below = key.first_below
        if below != sys.maxsize:
            below += moved[bisect_left(places, below)]
        yield key._replace(header=written(key.header), spans=list(map(written, key.spans)), first_below=below)


def _line_feeds(match: re.Match[str]) -> str:
    """Return a match of ``_OTHER_BREAK`` with line feeds, or as one end of a line where it has its own."""
    size = len(match[0])
    return f"{' ' * (size - 2)}\r\n" if match[0][-1] == "\n" else "\n" * size


def _private_keys(text: str) -> Iterator[PrivateKey]:
    """Yield what ``private_keys`` does, for a *text* with a marker and without escaped base64."""
    text = _OTHER_BREAK.sub(_line_feeds, text)  # of the same length, so that all places stay
    markers = list(_MARKER.finditer(text))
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
    first = _first_in_line(text, keys[False]) | _first_in_line(text, keys[True])
    if any(marker[1] == "END" for marker in markers):
        ends = [0, *(marker.end() for marker in markers)]
        stops = [*(marker.start() for marker in markers), len(text)]
        keys[False] = [
            found
            for found in keys[False]
            if (left := first.get(found.start())) is None
            or not _is_public_below(
                text, max(left, ends[i := bisect_left(ends, found.start() + 1) - 1]), stops[i], found
            )
        ]
    own: dict[str | None, list[re.Match[str]]] = {}
    for marker in markers:
        own.setdefault(marker[2], []).append(marker)
    starts: dict[str | None, list[int]] = {label: [] for label in own}
    starts["ENCRYPTED"] = [found.start() for found in keys[True]]
    every = sorted((*ciphers, *keys[False], *keys[True]), key=lambda found: found.start())
    evidence = _evidence(text, every)
    places_of_starts = [found.start() for found in every]
    headers = [marker for marker in markers if marker[1] == "BEGIN"]
    footed = [marker.start() for marker in markers if marker[1] == "END"]
    opened = [header.start() for header in headers]
    first_header = {header[2]: header.start() for header in reversed(headers)}
    begun: dict[str | None, list[re.Match[str]]] = {label: [] for label in own}
    end = 0
    for found in sorted((*ciphers, *keys[False]), key=lambda found: found.start()):
        if found.start() < end:
            continue  # a key can have another one inside, such as that of a curve in PKCS #8
        word = _FIRST_LINE.match(text, found.start())
        end = word.end() if word else end
        above = bisect_left(opened, found.start()) - 1
        # Some files have the wrong label, so that of the header above counts too.
        for label in {*_labels(found), headers[above][2] if above >= 0 else None} - {"ENCRYPTED"}:
            if label in own:
                begun[label].append(found)
    for label, matches in begun.items():
        places = [found.start() for found in matches]
        for found, place in zip(matches, places, strict=True):
            if found.re is _CIPHER:
                # The key of a field starts with the data below it, which can be below a
                # message that names a header. A key below a footer and then a header
                # starts another block, and data below it is of that one. A field above the
                # first header was only shown.
                if first_header.get(label, sys.maxsize) > found.start():
                    continue
                index = bisect_left(evidence[0], found.end())
                if index == len(evidence[0]):
                    continue
                place = evidence[0][index]
                if _next(places, _next(opened, _next(footed, found.end()))) <= place:
                    continue
            starts[label].append(place)
    footers: dict[int, re.Match[str]] = {}
    # Once: there can be as many labels as fields or footers.
    fields = [cipher.start() for cipher in ciphers]
    rest = _Rest(text, markers)
    for label, marked in own.items():
        footers |= _footers(text, marked, sorted(starts[label]), fields, rest)
    with_key = _with_key(headers, footers, every, evidence)
    others = {footers[place].start(): footers[place].end() for place in with_key}
    at = [marker.start() for marker in markers]
    beside = _beside(text, markers, footers)
    blocks = set(beside.values())
    closers = {footer.start() for footer in footers.values()}
    # Of the starts of a key that were read and rejected: the index of the next one to read.
    rejected: dict[bool, dict[int, int]] = {False: {}, True: {}}
    firsts: dict[tuple[int, int], tuple[re.Pattern[str], list[tuple[int, int]]]] = {}

    def start_below(pos: int, stop: int, encrypted: bool) -> tuple[re.Match[str] | None, bool]:
        """Return where the key between *pos* and *stop* starts, and whether that is its field.

        Blocks in one another search the same text. A start below the line of *pos* that
        was rejected is not read again, or that takes quadratic time. One with no marker
        between it and *stop* is, because *stop* can end its last line.
        """
        cipher = next(_within(ciphers, pos, stop), None)
        if cipher:
            return cipher, True
        places, next_one = keys[encrypted], rejected[encrypted]
        index = bisect_left(places, pos, key=lambda place: place.start())
        above = bisect_left(at, stop) - 1
        last = bisect_left(places, markers[above].end(), key=lambda place: place.start()) if above >= 0 else 0
        passed: list[int] = []
        start = None
        while index < len(places) and places[index].start() < stop:
            found = places[index]
            left = first.get(found.start())
            below_pos = left is not None and left >= pos
            if below_pos and index < last and index in next_one:
                passed.append(index)
                index = min(next_one[index], last)
                continue
            if left is None or _is_key_below(text, max(left, pos), stop, found, encrypted):
                start = found
                break
            # A footer in what stands before the lines can end the reading, so remember
            # a start only when a later footer cannot make it read more.
            if below_pos and _read_on(text, left, stop, found) == _read_on(text, left, len(text), found):
                passed.append(index)
            else:
                next_one.update(dict.fromkeys(passed, index))
                passed.clear()
            index += 1
        next_one.update(dict.fromkeys(passed, index))
        return start, False

    def below_footer(pos: int, footer: re.Match[str], encrypted: bool) -> list[tuple[int, int]]:
        """Return what another key printed at the same time left below the *footer* of a block."""
        start, cipher = start_below(pos, footer.start(), encrypted)
        if not start:
            return []
        place = (start.start(), _line_start(text, pos, start.start()))
        if place not in firsts:  # blocks in one another can have the same first line
            lines = _cut_off(text, pos, footer.start(), start, cipher)[:1]
            firsts[place] = _next_line(text, pos, start.start()), lines
        below, lines = firsts[place]
        return _lines_below(text, below, footer.end(), _next(at, footer.end()), lines[0]) if lines else []

    for index, marker in enumerate(markers):
        if marker[1] == "END":
            continue
        label, header = marker[2] or "", marker.span()
        below = _next(places_of_starts, header[1])
        encrypted = label == "ENCRYPTED"
        footer = footers.get(header[0])
        tail = below_footer(header[1], footer, encrypted) if footer and header[0] in blocks else []
        if header[0] in with_key:
            spans = [(header[0], footers[header[0]].end()), *tail]
            yield PrivateKey(label, header, True, True, True, spans, below)
            continue
        stop = markers[index + 1].start() if index + 1 < len(markers) else len(text)
        start, cipher = start_below(header[1], stop, encrypted)
        lines = _cut_off(text, header[1], stop, start, cipher) if start else []
        if start and lines and footer and footer.start() == stop:
            width = lines[0][1] - lines[0][0]
            lines += _above_footer(text, header[1], start.start(), width, lines[-1][1], stop)
        # A key printed at the same time can end between the lines of this one, or stand there whole.
        other = others.get(footers[stop].start() if stop in with_key else stop) if lines else None
        if start and other is not None:
            below_other = _next_line(text, header[1], start.start())
            lines += _lines_below(text, below_other, other, _next(at, other), lines[0])
        spans = [header]
        for line in lines:
            if _SPACE.fullmatch(text, spans[-1][1], line[0]):
                spans[-1] = (spans[-1][0], line[1])
            else:
                spans.append(line)
        spans += tail
        after = markers[index + 1] if index + 1 < len(markers) else None
        named = not lines and after is not None and after[1] == "END" and after[2] == marker[2]
        # An END line behind it that closes no block is one that text names with it.
        other_key = header[0] in beside and (not named or (after is not None and after.start() in closers))
        closed = not other_key and (named or footer is not None)
        yield PrivateKey(label, header, bool(lines) or other_key, False, closed, spans, below)
