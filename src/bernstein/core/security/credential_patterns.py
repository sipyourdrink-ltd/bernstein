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

#: What may stand between a header and its key: line breaks, quotes, a log or
#: diff prefix.
_GAP = r"(?s:(?:(?!-----).){0,80}?)" + _not_after("A-Za-z0-9/")

#: How the base64 of an unencrypted PKCS#8 key starts. The key is a SEQUENCE
#: that opens with the INTEGER 0 or 1 and another SEQUENCE; the alternatives
#: are the three encodings of its length.
_PKCS8_START = r"M(?:[A-H][AEIMQUYcgkosw048]CAQ[AE]w|I[E-H][A-Za-z0-9+/]AgE[AB]M|I[I-L][A-Za-z0-9+/]{2}[AQgw]IBA[DT])"

#: A header without a label, counted only when a key follows it. The compaction
#: gate refuses its whole input on a header without a footer, so text that
#: merely names the header must not match.
UNLABELLED_KEY = rf"-----BEGIN\s+PRIVATE\s+KEY-----(?={_GAP}{_PKCS8_START})"
UNLABELLED_KEY_BLOCK = UNLABELLED_KEY + _THROUGH_FOOTER

#: What the hook redactor removes: a key from header through footer. A header
#: with no key or no footer after it goes alone, together with the encryption
#: fields and base64 lines directly below, so the text around it is kept.
PEM_PRIVATE_KEY = re.compile(
    rf"{PEM_HEADER}(?:"
    rf"(?={_GAP}(?:(?:M[A-I]|b3BlbnNz)[A-Za-z0-9+/]{{30}}|Proc-Type:)){_THROUGH_FOOTER}"
    r"|(?:(?:\\+[rn]|\s)+(?:(?:Proc-Type|DEK-Info):[^\r\n\\]*|[A-Za-z0-9+/=]{16,}))*"
    r")"
)
