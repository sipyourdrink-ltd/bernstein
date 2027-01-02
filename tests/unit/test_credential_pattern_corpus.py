"""Recall and wrong holds of the secret checks on a seeded synthetic corpus.

Covers Anthropic (``sk-ant-``) and OpenAI project (``sk-proj-``) keys and PEM
private keys on the four checks that share ``credential_patterns``. Every fake
key is assembled at run time, so no key-shaped string is stored in this file.
"""

from __future__ import annotations

import base64
import datetime
import functools
import hashlib
import itertools
import json
import random
import re
import string
import textwrap
import time
import uuid
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed448, ed25519, rsa, x25519
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from bernstein.core.security import credential_patterns, guardrails, pii_output_gate, post_tool_enforcement
from bernstein.core.security.credential_patterns import private_keys
from bernstein.core.tokens import sensitive_gate
from bernstein.eval import incident_synthesizer

if TYPE_CHECKING:
    from collections.abc import Callable

_SEED = 20261222
_SAMPLES = 12
_CLEAN_PER_TEMPLATE = 25
_B64 = string.ascii_letters + string.digits + "+/"
_URL = string.ascii_letters + string.digits + "-_"
_HEX = "0123456789abcdef"
_DASHES = "-" * 5

#: How the base64 body starts under each label: lengths and algorithm only.
_BODY_START = {
    "": "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC",
    "RSA ": "MIIEpAIBAAKCAQEA",
    "EC ": "MHcCAQEEI",
    "OPENSSH ": "b3BlbnNzaC1rZXktdjEAAAAA",
    "ENCRYPTED ": "MIIFHDBOBgkqhkiG9w0BBQ0w",
}


def _rand(rng: random.Random, alphabet: str, length: int) -> str:
    return "".join(rng.choice(alphabet) for _ in range(length))


def _header(label: str = "", edge: str = "BEGIN") -> str:
    return f"{_DASHES}{edge} {label}PRIVATE KEY{_DASHES}"


def _body(rng: random.Random, label: str = "", lines: int = 3) -> list[str]:
    start = _BODY_START[label]
    return [start + _rand(rng, _B64, 64 - len(start)), *(_rand(rng, _B64, 64) for _ in range(lines - 1))]


def _pem(rng: random.Random, label: str = "") -> str:
    return "\n".join([_header(label), *_body(rng, label, rng.choice((1, 4, 25))), _header(label, "END")])


_FAMILIES: dict[str, Callable[[random.Random], str]] = {
    "anthropic": lambda rng: "sk-" + "ant-api03-" + _rand(rng, _URL, 93) + "AA",
    "openai_project": lambda rng: "sk-" + "proj-" + _rand(rng, _URL, 74) + "T3Blb" + "kFJ" + _rand(rng, _URL, 74),
    "pem_plain": _pem,
}

_CONTEXTS: tuple[Callable[[str], str], ...] = (
    lambda v: f"Use this one for the deploy: {v} and ping me when it is done.",
    lambda v: f"export DEPLOY_TOKEN={v}",
    lambda v: f'{{"api_key": "{v}", "region": "eu"}}',
    lambda v: json.dumps({"stdout": f"key follows\n{v}\n"}),
    lambda v: f"password: {v}",
    lambda v: f"curl -H 'X-Auth: {v}' https://api.internal.test/v1/jobs",
    # Escape sequences that put a letter or digit right before the key.
    lambda v: f"\x1b[32m{v}\x1b[0m",
    lambda v: f"\x1b[01;31m\x1b[K{v}\x1b[m\x1b[K",
    lambda v: f"GET /callback?state=1%26key%3D{v} HTTP/1.1",
    lambda v: rf"key\u003d{v}",
    lambda v: rf"key\x3d{v}",
    lambda v: f"key=3D{v}",
)

_CLEAN: tuple[Callable[[random.Random], str], ...] = (
    lambda rng: f"Fixed in commit {_rand(rng, _HEX, 40)}; see the trace.",
    lambda rng: f"request id {_rand(rng, _HEX, 8)}-{_rand(rng, _HEX, 4)}-{_rand(rng, _HEX, 12)} timed out",
    lambda rng: f"sha256:{_rand(rng, _HEX, 64)}",
    lambda rng: f"branch feat/task-ant-{_rand(rng, _HEX, 8)}-colony-optimisation-pass",
    lambda rng: f"slug desk-proj-{_rand(rng, _HEX, 8)}-floor-plan-for-the-office-move",
    lambda rng: f"git checkout -b feat/sk-proj-key-rotation-support-{rng.randrange(1000)}",
    lambda rng: f"ANTHROPIC_API_KEY=sk-ant-api03-your-key-goes-here  # ticket {rng.randrange(1000)}",
    lambda rng: f"OPENAI_API_KEY=sk-proj-REPLACE_WITH_YOUR_OWN_KEY  # ticket {rng.randrange(1000)}",
    lambda rng: f"Rotate every sk-ant- and sk-proj- key older than {rng.randrange(30, 90)} days.",
    lambda rng: f"api_key: <your-api-key-here>  # ticket {rng.randrange(1000)}",
    lambda rng: f'token = os.environ["SERVICE_{rng.randrange(100)}_TOKEN"]',
    lambda rng: f"{_DASHES}BEGIN PUBLIC KEY{_DASHES}\n{_rand(rng, _B64, 64)}\n{_DASHES}END PUBLIC KEY{_DASHES}",
    lambda rng: f"{_DASHES}BEGIN CERTIFICATE{_DASHES}\n{_rand(rng, _B64, 64)}",
    lambda rng: f"The loader rejects a file without the {_header()} line (issue {rng.randrange(1000)}).",
    lambda rng: f"max_tokens: {rng.randrange(1000, 9000)}",
)

#: name -> (holds the message, the key is stopped or removed)
_Check = tuple["Callable[[str], bool]", "Callable[[str, str], bool]"]


def _detector(holds: Callable[[str], bool]) -> _Check:
    return holds, lambda text, _secret: holds(text)


def _removed(secret: str, output: str) -> bool:
    """True when no 12 characters in a row of the key material are left in *output*."""
    lines = secret.split("\n")
    material = filter(None, lines[1:-1]) if len(lines) > 1 else lines
    return not any(line[i : i + 12] in output for line in material for i in range(max(1, len(line) - 11)))


def _compaction(text: str) -> sensitive_gate.GateDecision:
    return sensitive_gate.scan_for_sensitive_content(text, config=sensitive_gate.GateConfig())


def _compaction_stops(text: str, secret: str) -> bool:
    decision = _compaction(text)
    return decision.action == "refused" or (decision.action == "redacted" and _removed(secret, decision.text))


_CHECKS: dict[str, _Check] = {
    "merge_gate": _detector(lambda t: any(f.block_merge for f in pii_output_gate.scan_text(t))),
    "janitor": _detector(lambda t: guardrails.check_secrets(t)[0].bypass_immune),
    "hook_redactor": (
        lambda t: post_tool_enforcement.redact_tool_output(t) != t,
        lambda t, s: _removed(s, post_tool_enforcement.redact_tool_output(t)),
    ),
    "compaction_gate": (lambda t: _compaction(t).action != "allow", _compaction_stops),
}

#: Wrong holds per 10,000 clean messages, no more than before the patterns were
#: shared. Three checks hold the template that only names the plain PEM header
#: (1 message in 15). The compaction gate does not, but its own wider rules
#: redact the two placeholder assignments (2 in 15).
_MAX_HOLDS_PER_10K: dict[str, float] = {
    "merge_gate": 667,
    "janitor": 667,
    "hook_redactor": 667,
    "compaction_gate": 1334,
}


@pytest.mark.parametrize("family", _FAMILIES)
@pytest.mark.parametrize("check", _CHECKS)
def test_every_synthetic_key_is_caught(check: str, family: str) -> None:
    rng = random.Random(_SEED)
    _, caught = _CHECKS[check]
    missed: list[int] = []
    for index, wrap in enumerate(_CONTEXTS):
        for _ in range(_SAMPLES):
            secret = _FAMILIES[family](rng)
            text = wrap(secret)
            if not caught(text, secret):
                missed.append(index)
    total = len(_CONTEXTS) * _SAMPLES
    assert not missed, f"{check} {family}: recall {total - len(missed)}/{total}, missed contexts {sorted(set(missed))}"


@pytest.mark.parametrize("check", _CHECKS)
def test_a_key_with_a_long_run_of_letters_is_caught(check: str) -> None:
    rng = random.Random(_SEED)
    key = "sk-" + "proj-" + _rand(rng, string.ascii_letters, 74) + "T3Blb" + "kFJ" + _rand(rng, _URL, 74)
    assert _CHECKS[check][1](f"export DEPLOY_TOKEN={key}", key)


@pytest.mark.parametrize("check", _CHECKS)
def test_wrong_holds_on_clean_messages_stay_within_limit(check: str) -> None:
    rng = random.Random(_SEED)
    holds, _ = _CHECKS[check]
    messages = [template(rng) for template in _CLEAN for _ in range(_CLEAN_PER_TEMPLATE)]
    rate = 10_000 * sum(holds(m) for m in messages) / len(messages)
    assert rate <= _MAX_HOLDS_PER_10K[check], f"{check}: {rate:.0f} wrong holds per 10k clean messages"


@pytest.mark.parametrize(
    "branch",
    [
        "feat/sk-proj-2026-RotateSigningKeyNow",
        "fix/sk-proj-2026-Q4-RotateSigningKeys-In-All-Workspaces-v2",
        "feat/sk-proj-v2-UpdateV3SchemaV4AndMigrateV5SigningKeys",
    ],
)
@pytest.mark.parametrize("check", _CHECKS)
def test_no_check_holds_a_branch_name_that_starts_like_a_key(check: str, branch: str) -> None:
    assert not _CHECKS[check][0](f"git checkout -b {branch}")


@pytest.mark.parametrize("family", ["anthropic", "openai_project"])
@pytest.mark.parametrize("value", ["{key}.{rest}", "{rest}.{key}", "{rest}/{key}={rest}"])
def test_a_key_inside_a_longer_secret_leaves_none_of_it(family: str, value: str) -> None:
    """The generic assignment rules must still see the whole value."""
    rng = random.Random(_SEED)
    rest = _rand(rng, string.ascii_letters + string.digits, 25)
    text = f'api_key = "{value.format(key=_FAMILIES[family](rng), rest=rest)}"'
    assert post_tool_enforcement.redact_tool_output(text) == '[REDACTED]"'
    assert incident_synthesizer._redact(text) is None


@pytest.mark.parametrize("label", _BODY_START)
@pytest.mark.parametrize("escapes", [0, 1, 2])
def test_hook_redactor_removes_a_key_cut_off_before_its_footer(label: str, escapes: int) -> None:
    body = _body(random.Random(_SEED), label)
    text = "\n".join([_header(label), *body])
    for _ in range(escapes):
        text = json.dumps(text)
    out = post_tool_enforcement.redact_tool_output(text + "\nexit status 0")
    assert not any(line in out for line in body)
    assert "exit status 0" in out


def test_hook_redactor_removes_a_cut_off_key_below_its_encryption_fields() -> None:
    rng = random.Random(_SEED)
    body = [_rand(rng, _B64, 64) for _ in range(3)]
    fields = ["Proc-Type: 4,ENCRYPTED", f"DEK-Info: AES-256-CBC,{_rand(rng, _HEX, 32).upper()}", ""]
    out = post_tool_enforcement.redact_tool_output("\n".join([_header("RSA "), *fields, *body, "exit status 0"]))
    assert out == "\n".join(["[REDACTED]", *fields, "[REDACTED]", "exit status 0"])


@pytest.mark.parametrize("label", ["", "RSA "])
@pytest.mark.parametrize(
    "below",
    [
        "",
        "\nдля נמשך",
        "\nthe encrypted body follows",
        f"\nsha256 {'0a' * 32}",
    ],
)
def test_encryption_fields_without_a_key_stay(label: str, below: str) -> None:
    """A page can show what the fields look like between a header and a footer."""
    fields = f"Proc-Type: 4,ENCRYPTED\nDEK-Info: AES-256-CBC,{'0A' * 16}{below}"
    text = f"Expected {_header(label)}\n{fields}\nand then {_header(label, 'END')}, see above"
    assert post_tool_enforcement.redact_tool_output(text) == text.replace(_header(label), "[REDACTED]")
    assert label or _compaction(text).action == "allow"
    rng = random.Random(_SEED)
    fields = ["Proc-Type: 4,ENCRYPTED", f"DEK-Info: AES-256-CBC,{_rand(rng, _HEX, 32).upper()}", ""]
    body = [_rand(rng, _B64, 64) for _ in range(3)]
    for key in (_pem(rng, label), "\n".join([_header(label), *fields, *body, _header(label, "END")])):
        out = post_tool_enforcement.redact_tool_output(f"{text}\n{key}\n{text}")
        assert out == "\n[REDACTED]\n".join([text.replace(_header(label), "[REDACTED]")] * 2)


@pytest.mark.parametrize("label", ["", "RSA "])
@pytest.mark.parametrize("closed", [True, False])
def test_encryption_fields_named_above_the_first_header_stay(label: str, closed: bool) -> None:
    """A page can name the field first, and show a fingerprint and a footer further down."""
    example = [_header(label), "...", _header(label, "END")] if closed else [_header(label)]
    fingerprint = _rand(random.Random(_SEED), _B64, 43)
    field = f"Old files have `DEK-Info: AES-128-CBC,{'0A' * 16}`."
    text = "\n".join([field, *example, fingerprint, f"It ends at {_header(label, 'END')}."])
    assert post_tool_enforcement.redact_tool_output(text) == text.replace(_header(label), "[REDACTED]")
    assert label or _compaction(text).action == "allow"


def test_a_line_with_very_many_numbers_is_not_made_a_pattern() -> None:
    """A pattern with 25,000 numbers takes seconds to compile."""
    line = "word 12 " * 1001
    text, start = f"\n{line}\n{line}", len(line) + 1
    assert credential_patterns._prefix(text, 0, start) == "(?!)"
    assert re.fullmatch(credential_patterns._prefix(text, 0, start - 8), line[:-8])


@pytest.mark.parametrize("label", ["", "RSA "])
def test_encryption_fields_above_a_path_stay(label: str) -> None:
    fields = f"DEK-Info: AES-256-CBC,{'0A' * 16}\nsee docs/security/v2/encryption1"
    text = f"Expected {_header(label)}\n{fields}\nand then {_header(label, 'END')}, see above"
    assert post_tool_enforcement.redact_tool_output(text) == text.replace(_header(label), "[REDACTED]")


@pytest.mark.parametrize("width", [12, 16, 64])
@pytest.mark.parametrize("labels", [("RSA ", "RSA "), ("RSA ", "EC "), ("RSA ", "")])
@pytest.mark.parametrize("both", [True, False])
def test_an_encrypted_key_mixed_with_another_one_leaves_no_line(
    width: int, labels: tuple[str, str], both: bool
) -> None:
    """The first data below the fields can be that of the other key."""
    rng = random.Random(_SEED)
    for _ in range(40):
        queues = []
        for label, encrypted in zip(labels, (True, both), strict=True):
            data = _rand(rng, _B64, 640) if encrypted else "".join(_body(rng, label, 10))
            fields = ["Proc-Type: 4,ENCRYPTED", f"DEK-Info: AES-256-CBC,{_rand(rng, _HEX, 32).upper()}", ""]
            body = [data[pos : pos + width] for pos in range(0, len(data), width)]
            queues.append([_header(label), *(fields if encrypted else []), *body, _header(label, "END")])
        shown = {line for queue in queues for line in queue if _DASHES not in line and ":" not in line and line}
        lines = [queues[0].pop(0) for _ in range(3)]
        while any(queues):
            lines.append(rng.choice([queue for queue in queues if queue]).pop(0))
        out = post_tool_enforcement.redact_tool_output("\n".join(["before", *lines, "after"]))
        assert not [line for line in shown if line in out]
        assert out.startswith("before\n[REDACTED]")
        assert out.endswith("[REDACTED]\nafter")


@pytest.mark.parametrize("width", [12, 16, 64])
@pytest.mark.parametrize("joint", ["\n", "\\n", " ", ""])
@pytest.mark.parametrize("above", [1, 3, 4])
@pytest.mark.parametrize(
    "named",
    [["BEGIN"], ["END"], ["END", "BEGIN"], ["BEGIN", "END"], ["END BEGIN"], ["BEGIN END"], ["END BEGIN", "END"]],
)
def test_markers_named_above_the_body_of_an_encrypted_key_leave_none_of_it(
    width: int, joint: str, above: int, named: list[str]
) -> None:
    rng = random.Random(_SEED)
    data = _rand(rng, _B64, 640)
    body = [data[pos : pos + width] for pos in range(0, len(data), width)]
    fields = ["Proc-Type: 4,ENCRYPTED", f"DEK-Info: AES-256-CBC,{_rand(rng, _HEX, 32).upper()}", ""]
    lines = [_header("RSA "), *fields, *body, _header("RSA ", "END")]
    lines[above:above] = [f"no {' or '.join(_header('RSA ', kind) for kind in kinds.split())} yet" for kinds in named]
    text = joint.join(lines) + "\ndone"
    for out in (post_tool_enforcement.redact_tool_output(text), _compaction(text).text):
        assert not [line for line in body if line in out]
        assert out.endswith("]\ndone")


def test_another_key_between_the_fields_and_the_data_of_an_encrypted_key_leaves_no_line() -> None:
    rng = random.Random(_SEED)
    body = [_rand(rng, _B64, 64) for _ in range(6)]
    other = _body(rng, "OPENSSH ")
    lines = [
        *(_header("RSA "), "Proc-Type: 4,ENCRYPTED", f"DEK-Info: AES-256-CBC,{_rand(rng, _HEX, 32).upper()}"),
        f"expected {_header('RSA ', 'END')} before {_header('RSA ')}",
        *(_header("OPENSSH "), *other, _header("OPENSSH ", "END")),
        *(*body, _header("RSA ", "END"), "done"),
    ]
    text = "\n".join(lines)
    for out in (post_tool_enforcement.redact_tool_output(text), _compaction(text).text):
        assert not [line for line in (*body, *other) if line in out]
        assert out.endswith("done")


def test_a_message_in_a_key_without_line_breaks_leaves_none_of_it() -> None:
    rng = random.Random(_SEED)
    body = [_rand(rng, _B64, 12) for _ in range(15)]
    fields = f"Proc-Type: 4,ENCRYPTEDDEK-Info: AES-256-CBC,{_rand(rng, _HEX, 32).upper()}"
    named = f"WARN got {_header('EC ')} twice{body[0]}{_header('EC ', 'END')}"
    text = f"{_header('EC ')}{fields}{named}{''.join(body[1:])}{_header('EC ', 'END')}\ndone"
    for out in (post_tool_enforcement.redact_tool_output(text), _compaction(text).text):
        assert not [line for line in body if line in out]
        assert out.endswith("done")


@pytest.mark.parametrize("joint", [" ", ""])
@pytest.mark.parametrize("fields", [False, True])
def test_a_header_named_in_a_key_on_one_line_leaves_none_of_it(joint: str, fields: bool) -> None:
    rng = random.Random(_SEED)
    body = [_rand(rng, _B64, 64) for _ in range(3)] if fields else _body(rng, "RSA ")
    above = [f"DEK-Info: AES-256-CBC,{_rand(rng, _HEX, 32).upper()}"] if fields else []
    text = joint.join([_header("RSA "), *above, *body[:2], _header("RSA "), body[2], _header("RSA ", "END")]) + "\ndone"
    for out in (post_tool_enforcement.redact_tool_output(text), _compaction(text).text):
        assert not [line for line in body if line in out]
        assert out.endswith("done")


@pytest.mark.parametrize("width", [16, 64])
@pytest.mark.parametrize("joint", [" ", ""])
@pytest.mark.parametrize("fields", [False, True])
def test_a_header_and_then_a_footer_named_in_a_key_on_one_line_leave_none_of_it(
    joint: str, fields: bool, width: int
) -> None:
    rng = random.Random(_SEED)
    body = [_rand(rng, _B64, 64) for _ in range(4)] if fields else _body(rng, "RSA ")
    body = [*body[:2], *(line[at : at + width] for line in body[2:] for at in range(0, len(line), width))]
    above = [f"DEK-Info: AES-256-CBC,{_rand(rng, _HEX, 32).upper()}"] if fields else []
    named = [_header("RSA "), body[1], _header("RSA ", "END")]
    text = joint.join([_header("RSA "), *above, body[0], *named, *body[2:], _header("RSA ", "END")]) + "\ndone"
    for out in (post_tool_enforcement.redact_tool_output(text), _compaction(text).text):
        assert not [line for line in body if line in out]
        assert out.endswith("done")


@pytest.mark.parametrize("joint", [" ", ""])
@pytest.mark.parametrize("fields", [False, True])
@pytest.mark.parametrize("footer_first", [False, True])
def test_one_message_in_a_key_on_one_line_leaves_none_of_it(joint: str, fields: bool, footer_first: bool) -> None:
    rng = random.Random(_SEED)
    body = [_rand(rng, _B64, 64) for _ in range(4)] if fields else _body(rng, "RSA ")
    above = [f"DEK-Info: AES-256-CBC,{_rand(rng, _HEX, 32).upper()}"] if fields else []
    if footer_first:
        lines = [*body[:2], "expected", _header("RSA ", "END"), "before", _header("RSA "), *body[2:]]
    else:
        lines = [*body, "must start with", _header("RSA ")]
    text = joint.join([_header("RSA "), *above, *lines, _header("RSA ", "END")]) + "\ndone"
    for out in (post_tool_enforcement.redact_tool_output(text), _compaction(text).text):
        assert not [line for line in body if line in out]
        assert out.endswith("done")


@pytest.mark.parametrize("start", ["MIIEvQIBADANBg", "MIG2AgEAMBAGByqG"])
@pytest.mark.parametrize("below", [" ", "\n\nLoading\n\nCall load(path) with the path of the file.\n\n"])
def test_a_sentence_that_shows_how_a_key_starts_hides_no_text(start: str, below: str) -> None:
    rest = f" and `{_header('', 'END')}`, and its base64 starts with `{start}`.{below}Is `{_header('', 'END')}` there?"
    text = f"A file has all between `{_header('')}`{rest}"
    assert post_tool_enforcement.redact_tool_output(text).endswith(rest)
    assert _compaction(text).text == text


@pytest.mark.parametrize("label", ["", "RSA "])
@pytest.mark.parametrize("joint", ["\n", " "])
def test_data_far_below_shown_encryption_fields_does_not_count(label: str, joint: str) -> None:
    """A page goes on below its example, and there can be a digest in base64."""
    sample = joint.join([_header(label), f"DEK-Info: AES-256-CBC,{'0A' * 16}", _header(label, "END")])
    text = f"{sample}\nThe next part.\nintegrity sha512-{_rand(random.Random(_SEED), _B64, 86)}==\nThe end."
    assert post_tool_enforcement.redact_tool_output(text) == text.replace(_header(label), "[REDACTED]")


@pytest.mark.parametrize("label", ["", "RSA "])
@pytest.mark.parametrize("ending", ["", "The footer is {footer}."])
@pytest.mark.parametrize(
    "shown",
    [
        "Internationalization",
        "InternationalizationV2",
        "See https://example.test/v2/EncryptionGuide",
        "See docs/v2/EncryptionGuideForOperators, then call loadEncryptedKeyV2.",
    ],
)
def test_names_and_paths_below_shown_encryption_fields_are_no_key(label: str, ending: str, shown: str) -> None:
    above = f"{_header(label)}\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-256-CBC,{'0A' * 16}"
    text = f"{above}\n\n{shown}\n\nMore text.\n{ending.format(footer=_header(label, 'END'))}"
    assert post_tool_enforcement.redact_tool_output(text) == text.replace(_header(label), "[REDACTED]")
    if not label:
        assert _compaction(text).text == text


@pytest.mark.parametrize("fields", [False, True])
def test_a_path_between_a_key_and_a_named_footer_stays(fields: bool) -> None:
    rng = random.Random(_SEED)
    above = [f"DEK-Info: AES-256-CBC,{_rand(rng, _HEX, 32).upper()}", ""] if fields else []
    key = "\n".join([_header("RSA "), *above, *_body(rng, "RSA "), _header("RSA ", "END")])
    rest = f"\nSee https://example.test/v2/EncryptionGuideForOperators.\nA key ends with {_header('RSA ', 'END')}."
    assert post_tool_enforcement.redact_tool_output(key + rest) == "[REDACTED]" + rest


@pytest.mark.parametrize("first", ["Encryption" * 6 + "V2/a", "Encryption" * 6 + "+/Xa"])
@pytest.mark.parametrize("rest", [1, 5])
def test_the_first_line_of_an_encrypted_key_looks_like_words_above_a_named_header(first: str, rest: int) -> None:
    rng = random.Random(_SEED)
    body = [first, *(_rand(rng, _B64, 64 if rest > 1 else 44) for _ in range(rest))]
    above = [_header("RSA "), "Proc-Type: 4,ENCRYPTED", f"DEK-Info: AES-256-CBC,{_rand(rng, _HEX, 32).upper()}", ""]
    lines = [*above, first, f"error: no {_header('RSA ')} found", *body[1:], _header("RSA ", "END")]
    for joint in ("\n", "\\n", " "):
        assert post_tool_enforcement.redact_tool_output(joint.join([*lines, "done"])) == f"[REDACTED]{joint}done"


@pytest.mark.parametrize("tail", ["EncryptionGuide9x/2Qz7+B", "EncryptionGuideBelow9x/2Qz7+"])
def test_the_end_of_a_key_on_one_line_looks_like_words_below_a_named_footer(tail: str) -> None:
    rng = random.Random(_SEED)
    end = _header("", "END")
    text = " ".join([_header(""), "MIIEvQIBADANBgkqhkiG9w0BAQEF", _rand(rng, _B64, 92), "expected", end, tail, end])
    for out in (post_tool_enforcement.redact_tool_output(text + " done"), _compaction(text + " done").text):
        assert tail not in out
        assert out.endswith("] done")


@pytest.mark.parametrize("footer", [False, True])
def test_an_encrypted_key_whose_first_line_looks_like_words_is_removed(footer: bool) -> None:
    rng = random.Random(_SEED)
    body = ["Encryption" * 6 + "V2/a", *(_rand(rng, _B64, 64) for _ in range(5))]
    above = [_header("RSA "), "Proc-Type: 4,ENCRYPTED", f"DEK-Info: AES-256-CBC,{_rand(rng, _HEX, 32).upper()}", ""]
    out = post_tool_enforcement.redact_tool_output("\n".join([*above, *body, *[_header("RSA ", "END")][: int(footer)]]))
    assert not [line for line in body if line in out]


@pytest.mark.parametrize("joint", ["\n", " "])
def test_other_base64_that_starts_like_an_openssh_key_is_no_key(joint: str) -> None:
    name = base64.b64encode(b"openssh-key-format.txt").decode()
    text = joint.join([_header("OPENSSH "), "Expected", name, "and then", _header("OPENSSH ", "END"), "at the end."])
    assert post_tool_enforcement.redact_tool_output(text) == text.replace(_header("OPENSSH "), "[REDACTED]")
    plain = text.replace("OPENSSH ", "")
    assert _compaction(plain).text == plain


_PROSE = "Жди: e\u0301, עברית. Продолжение отчёта."


def _digest(name: str) -> str:
    return base64.b64encode(hashlib.new(name, b"release").digest()).decode()


#: What a page can show between a header and a footer that it names. None is a key.
_FRAGMENTS = {
    "format identifier": credential_patterns._OPENSSH,
    "part of the format identifier": credential_patterns._OPENSSH[:12],
    "encryption fields": f"Proc-Type: 4,ENCRYPTED\nDEK-Info: AES-256-CBC,{'0A' * 16}",
    "fields and a word": f"DEK-Info: AES-256-CBC,{'0A' * 16}\n\nInternationalization",
    "fields and a link": f"DEK-Info: AES-256-CBC,{'0A' * 16}\n\nSee https://example.test/v2/EncryptionGuide",
    "file name": base64.b64encode(b"openssh-key-format.txt").decode(),
    "MD5": _digest("md5"),
    "SHA-1": _digest("sha1"),
    "SHA-256": _digest("sha256"),
    "SHA-512": _digest("sha512"),
    "named SHA-384": "integrity sha384-" + _digest("sha384"),
    "hexadecimal checksum": hashlib.sha512(b"release").hexdigest(),
    "public keys": "\n".join(
        f"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI{_digest('sha256')[:43]} host{n}" for n in range(3)
    ),
}


@pytest.mark.parametrize("label", ["", "RSA "])
@pytest.mark.parametrize("above", ["", credential_patterns._OPENSSH, f"DEK-Info: AES-256-CBC,{'0A' * 16}"])
@pytest.mark.parametrize("fragment", _FRAGMENTS)
def test_prose_between_a_named_header_and_footer_stays_without_enough_of_a_key(
    label: str, above: str, fragment: str
) -> None:
    """A page can name both and show a short part of the format, a checksum or a file name between them."""
    cipher = base64.b64encode((10).to_bytes(4) + b"aes256-ctr" + bytes(3)).decode()
    shown = "\n".join([above, _PROSE, _FRAGMENTS[fragment], _PROSE])
    text = f"Expected {_header(label)}\n{shown}\nand {_header(label, 'END')} here.\nA cipher name: {cipher}"
    out = post_tool_enforcement.redact_tool_output(text)
    assert out.count(_PROSE) == 2
    assert out.endswith(f"\nand {_header(label, 'END')} here.\nA cipher name: {cipher}")
    if not label:
        assert _PROSE in _compaction(text).text or _compaction(text).action == "refused"


@pytest.mark.parametrize("label", ["", "RSA "])
@pytest.mark.parametrize("above", ["", f"The format starts with {credential_patterns._OPENSSH[:12]}"])
def test_a_header_and_footer_around_a_whole_key_keep_the_prose_between(label: str, above: str) -> None:
    """The key inside has a header and a footer of its own, so it is no evidence for the outer ones."""
    pem = _pem(random.Random(_SEED), "EC ")
    text = f"expected {_header(label)}\n{above}\n{_PROSE}\n{pem}\n{_PROSE}\nand {_header(label, 'END')}"
    want = text.replace(pem, "[REDACTED]").replace(_header(label), "[REDACTED]")
    assert post_tool_enforcement.redact_tool_output(text) == want


@pytest.mark.parametrize("kind", ["certificate", "request", "revocation list", "public key"])
def test_a_public_file_behind_an_example_is_no_more_of_its_key(kind: str) -> None:
    """A page can show a short example, then a certificate, and then name the footer once more."""
    rng = random.Random(_SEED)
    key = _rsa_key(2048)
    public = _public(kind, key) if kind == "public key" else _signed(kind, key)
    short = _body(rng, "", 1)[0][:40]
    example = f"{_header()}\n{short}...\n{_header(edge='END')}"
    text = f"{_PROSE}\n{example}\n{_PROSE}\n{public}\n{_PROSE} {_header(edge='END')}\n{_PROSE}"
    want = text.replace(f"{_header()}\n{short}", "[REDACTED]")
    assert post_tool_enforcement.redact_tool_output(text) == want


@pytest.mark.parametrize("between", ["--", "...", "[1234 bytes omitted]"])
@pytest.mark.parametrize("line", ["{0}", "2026-12-24T10:00:{n} app | {0}", "    {0}"])
def test_the_last_line_of_a_key_cut_in_the_middle_is_removed(between: str, line: str) -> None:
    """A search or a preview shows only the first and the last lines of a key file."""
    pem = _rsa_key(2048).private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode().strip().split("\n")
    shown = [pem[0], pem[1], between, pem[-2], pem[-1]]
    text = "\n".join(["before", *(line.format(part, n=n) for n, part in enumerate(shown, 10)), "after"])
    assert _compaction_stops(text, pem[-2])
    out = post_tool_enforcement.redact_tool_output(text)
    assert pem[1] not in out
    assert pem[-2] not in out
    assert between in out
    assert out.startswith("before\n") and out.endswith("\nafter")


@pytest.mark.parametrize(
    "above", ["The end of the file is missing.", "0123456789abcdef" * 2, "docs/keys/ServerKeyRotation"]
)
def test_other_text_above_the_footer_of_an_example_stays(above: str) -> None:
    text = "\n".join([_header(), _body(random.Random(_SEED), "", 1)[0], "...", above, _header(edge="END")])
    assert above in post_tool_enforcement.redact_tool_output(text)


@pytest.mark.parametrize(
    "generate",
    [
        pytest.param(lambda: ec.generate_private_key(ec.SECP256R1()), id="p256"),
        pytest.param(ed25519.Ed25519PrivateKey.generate, id="ed25519"),
        pytest.param(ed448.Ed448PrivateKey.generate, id="ed448"),
        pytest.param(x25519.X25519PrivateKey.generate, id="x25519"),
    ],
)
@pytest.mark.parametrize("width", [16, 20, 32, 44, 64])
def test_a_short_key_with_text_between_its_lines_is_removed(
    generate: Callable[[], ed25519.Ed25519PrivateKey], width: int
) -> None:
    """A key that says it is short needs less than a long one, and its last line can look like a digest."""
    pem = generate().private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode().strip()
    above, data, footer = _split(pem, width, wrapped=False)
    lines = [above[0], *(line for part in data for line in (part, "worker 2 is ready")), footer]
    out = post_tool_enforcement.redact_tool_output("\n".join(["before", *lines, "after"]))
    assert out == "before\n[REDACTED]\nafter"


def test_a_key_that_ends_behind_the_footer_of_the_key_mixed_into_it_leaves_no_line() -> None:
    """All long lines of the outer key are inside the inner pair, and only its short last one is behind it."""
    rng = random.Random(_SEED)
    outer, inner = _body(rng, "ENCRYPTED ", 3), _body(rng, "", 3)
    last = _rand(rng, _B64, 10) + "=="
    mixed = [line for pair in zip(outer, inner, strict=True) for line in pair]
    lines = [_header("ENCRYPTED "), _header(), *mixed, _header(edge="END"), last, _header("ENCRYPTED ", "END")]
    out = post_tool_enforcement.redact_tool_output("\n".join(["before", *lines, "after"]))
    assert out == "before\n[REDACTED]\nafter"


def test_a_key_around_two_keys_that_overlap_leaves_no_line() -> None:
    """The two inner pairs share lines, and counting these twice would hide the data of the outer key."""
    rng = random.Random(_SEED)
    outer, first, second = _body(rng, "OPENSSH ", 6), _body(rng, "ENCRYPTED ", 8), _body(rng, "RSA ", 8)
    lines = [_header("OPENSSH "), *outer[:2], _header("ENCRYPTED "), *first[:2], _header("RSA "), *first[2:]]
    lines += [_header("ENCRYPTED ", "END"), *second, _header("RSA ", "END"), *outer[2:], _header("OPENSSH ", "END")]
    out = post_tool_enforcement.redact_tool_output("\n".join(["before", *lines, "after"]))
    assert not [line for line in [*outer, *first, *second] if line in out]
    assert out.startswith("before\n[REDACTED]") and out.endswith("[REDACTED]\nafter")


@pytest.mark.parametrize("size", [12, 16, 23, 24])
def test_long_data_below_a_part_of_the_openssh_fixed_text_stays(size: int) -> None:
    """Enough base64 for a key is not one when the only start of a key is text that all keys share."""
    data = _rand(random.Random(_SEED), _B64, 200)
    part = "b3BlbnNzaC1rZXktdjEAAAAA"[:size]
    text = f"The format, {_header()}\n{part}\n{data}\nExpected {_header(edge='END')} here."
    assert post_tool_enforcement.redact_tool_output(text) == text.replace(_header(), "[REDACTED]")
    assert _compaction(text).action == "allow"


@pytest.mark.parametrize("name", ["md5", "sha1", "sha256"])
def test_a_checksum_below_shown_encryption_fields_stays(name: str) -> None:
    text = f"{_header()}\nDEK-Info: AES-256-CBC,{'0A' * 16}\n\n{_digest(name)}\n{_PROSE}"
    assert post_tool_enforcement.redact_tool_output(text) == text.replace(_header(), "[REDACTED]")
    assert _compaction(text).action == "allow"


_DEK = f"DEK-Info: AES-256-CBC,{'0A' * 16}"
#: The first 32 characters of an unencrypted RSA key, which says that it is long.
_LONG_START = _BODY_START[""]


def _unlike_a_digest(length: int) -> str:
    """Return base64 of *length* characters that is no word, checksum or digest."""
    return (_rand(random.Random(_SEED), _B64, length - 2) + "q7")[-length:]


def _whole(*between: str, label: str = "") -> bool:
    """Tell whether all from a header to its footer is taken as a key, with *between* in between."""
    text = "\n".join([_header(label), *between, _header(label, "END")])
    return next(iter(private_keys(text))).whole


@pytest.mark.parametrize(("size", "whole"), [(99, False), (100, True)])
def test_a_long_key_takes_100_characters(size: int, whole: bool) -> None:
    assert _whole(_LONG_START, _unlike_a_digest(size - len(_LONG_START))) is whole


@pytest.mark.parametrize(("size", "whole"), [(63, False), (64, True)])
def test_data_below_an_encryption_field_takes_64_characters(size: int, whole: bool) -> None:
    assert _whole(_DEK, _unlike_a_digest(size), label="RSA ") is whole


@pytest.mark.parametrize(("size", "whole"), [(31, False), (32, True)])
def test_a_key_that_says_it_has_64_characters_takes_half_of_them(size: int, whole: bool) -> None:
    start = "MC4CAQAwBQYDK2Vw"
    assert _whole(start, _unlike_a_digest(size - len(start))) is whole


@pytest.mark.parametrize(
    "shown",
    [
        pytest.param(_unlike_a_digest(22) + "==", id="md5 shape"),
        pytest.param(_unlike_a_digest(27) + "=", id="sha1 shape"),
        pytest.param(_unlike_a_digest(43) + "=", id="sha256 shape"),
        pytest.param(_unlike_a_digest(86) + "==", id="sha512 shape"),
        pytest.param("sha1-" + _unlike_a_digest(30), id="sha1 name"),
        pytest.param("SHA256:" + _unlike_a_digest(43), id="sha256 name"),
        pytest.param("sha384-" + _unlike_a_digest(64), id="sha384 name"),
        pytest.param("ssh-rsa " + _unlike_a_digest(68), id="ssh name"),
        pytest.param("ecdsa-sha2-nistp256 " + _unlike_a_digest(68), id="ecdsa name"),
        pytest.param("0123456789abcdef" * 4, id="hexadecimal"),
        pytest.param("InternationalizationDocumentationReference", id="words"),
        pytest.param(credential_patterns._OPENSSH, id="openssh fixed text"),
        pytest.param(_unlike_a_digest(11), id="short runs"),
    ],
)
def test_what_is_no_data_of_a_key_does_not_add_up(shown: str) -> None:
    assert not _whole(_LONG_START, *[shown] * 12)


def test_a_public_key_between_a_header_and_footer_named_below_a_shown_field_stays() -> None:
    """A field above the first header was only shown, so no key starts below it."""
    public = ed25519.Ed25519PrivateKey.generate().public_key()
    block = public.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode().strip()
    rsa_public = rsa.generate_private_key(65537, 2048).public_key()
    long_block = rsa_public.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode().strip()
    for label, shown in itertools.product(["", "RSA "], [block, long_block]):
        text = f"{_DEK}\nIt starts with {_header(label)}\n{shown}\nand ends with {_header(label, 'END')} here."
        assert post_tool_enforcement.redact_tool_output(text) == text.replace(_header(label), "[REDACTED]")


def test_a_certificate_below_shown_encryption_fields_is_not_their_data() -> None:
    begin, end = f"{_DASHES}BEGIN CERTIFICATE{_DASHES}", f"{_DASHES}END CERTIFICATE{_DASHES}"
    block = "\n".join([begin, "MIIDdzCCAl+gAwIBAgIEAgAAuTANBgkqhkiG9w0BAQUF", _unlike_a_digest(44), end])
    text = f"Expected {_header('RSA ')}\n{_DEK}\n{block}\n{_PROSE}"
    assert post_tool_enforcement.redact_tool_output(text) == text.replace(_header("RSA "), "[REDACTED]")


@pytest.mark.parametrize(
    "der",
    [
        # SEC1 on secp128r1 without the public key: 44 characters, as long as a SHA-256 digest.
        pytest.param(
            bytes.fromhex("301e0201010410") + bytes(range(100, 116)) + bytes.fromhex("a00706052b8104001c"), id="44"
        ),
        # SEC1 on secp112r1 with the public key: 88 characters, as long as a SHA-512 digest.
        pytest.param(
            bytes.fromhex("303e020101040e")
            + bytes(range(100, 114))
            + bytes.fromhex("a00706052b81040006a120031e0004")
            + bytes(range(150, 178)),
            id="88",
        ),
    ],
)
def test_a_short_key_behind_a_written_break_is_taken_whole(der: bytes) -> None:
    text = "\\n".join([_header("EC "), base64.b64encode(der).decode(), _header("EC ", "END")])
    assert next(iter(private_keys(f'{{"key": "{text}"}}'))).whole


def test_a_key_in_json_that_escapes_slashes_leaves_no_line() -> None:
    rng = random.Random(_SEED)
    data = "/".join(_rand(rng, string.ascii_letters + string.digits, 9) for _ in range(11))[:108]
    lines = [_header("EC "), "Proc-Type: 4,ENCRYPTED", _DEK, "", data[:64], data[64:], _header("EC ", "END")]
    text = json.dumps({"key": "\n".join(lines)}).replace("/", "\\/")
    assert next(iter(private_keys(text))).whole


@pytest.mark.parametrize(
    ("char", "written", "times"),
    [
        ("/", r"\/", 1),
        ("/", r"\\\/", 2),
        ("/", r"\u002f", 1),
        ("+", r"\u002B", 1),
        ("+", r"\\u002b", 2),
        ("=", r"\u003d", 1),
    ],
)
@pytest.mark.parametrize("footer", [False, True])
def test_a_key_is_found_the_same_when_json_escapes_its_characters(
    char: str, written: str, times: int, footer: bool
) -> None:
    rng = random.Random(_SEED)
    ed25519_start = "MC4CAQAwBQYDK2VwBCIEI"
    for body in (
        [ed25519_start + "/+" + _rand(rng, _B64, 40) + "="],
        [line[:40] + "/+/" + line[43:] for line in _body(rng)] + [_rand(rng, _B64, 30) + "/+="],
    ):
        plain = "\n".join(["before a/b", _header(), *body, *([_header(edge="END")] if footer else []), "after a+b=c/d"])
        for _ in range(times):
            plain = json.dumps({"log": plain})
        text = plain.replace(char, written)
        keys = list(private_keys(text))
        shown = [[text[a:b].replace(written, char) for a, b in key.spans] for key in keys]
        assert shown == [[plain[a:b] for a, b in key.spans] for key in private_keys(plain)]
        assert keys[0].found
        output = post_tool_enforcement.redact_tool_output(text).replace(written, char)
        assert _removed(f"\n{plain}\n", output) is False  # the text around the key stays
        assert _removed("\n".join([_header(), *body, ""]), output)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(f"{_header()}\n{_LONG_START[:12]}\n" * 8000 + f"{_header(edge='END')}\n" * 8000, id="nested"),
        pytest.param(f"{_header()} {_LONG_START[:12]} {_header(edge='END')} " * 32000, id="one line"),
    ],
)
def test_many_headers_with_footers_do_not_take_quadratic_time(text: str) -> None:
    begin = time.perf_counter()
    assert any(private_keys(text))
    assert time.perf_counter() - begin < 10  # under 1 s, and more than 15 s when each pair reads all below it


@pytest.mark.parametrize("below", ["", _DEK], ids=["alone", "field below"])
@pytest.mark.parametrize("label", ["", "RSA "])
def test_a_key_start_among_words_does_not_give_the_outer_header_the_inner_key(label: str, below: str) -> None:
    """The outer header gets a footer here, and only the key inside it is data.

    An encryption field below the inner key does not change that.
    """
    start = _LONG_START + "InternationalizationDocumentationReferenceConfiguration"
    pem = _pem(random.Random(_SEED), "EC ")
    text = f"expected {_header(label)}\n{_PROSE}\n{start}\n{pem}\n{below}\n{_PROSE}\nand {_header(label, 'END')}"
    assert post_tool_enforcement.redact_tool_output(text).count(_PROSE) == 2


def test_the_first_start_of_a_key_sets_how_much_is_enough() -> None:
    short = "MC4CAQAwBQYDK2VwBCIEI" + _unlike_a_digest(16)
    assert _whole(short, _LONG_START)
    assert not _whole(_LONG_START, short)


def test_padded_data_longer_than_a_digest_below_encryption_fields_is_removed() -> None:
    """A legacy key on P-256 without its public part is 88 characters, the length of a SHA-512 digest."""
    data = _unlike_a_digest(86) + "=="
    out = post_tool_enforcement.redact_tool_output(f"{_header('EC ')}\n{_DEK}\n\n{data}")
    assert data[:12] not in out


def test_random_and_cut_data_below_a_header_raises_nothing() -> None:
    """The first bytes of a key are read as DER, so any bytes must be safe to read."""
    rng = random.Random(_SEED)
    heads = [b"0", b"0\x80", b"0\x81", b"0\x82\x01", b"0\x83\xff\xff\xff"]
    fields = [b"", b"\2\1\0", b"\2\1\0\x30", b"\2\1\0\x30\0", b"\2\1\1\x30\x81", b"\2\1\1\x30\x7f\6", b"\x30\0"]
    samples = [head + field for head in heads for field in fields]
    samples += [head + rng.choice(fields) + rng.randbytes(rng.randrange(20)) for head in heads for _ in range(400)]
    for number, raw in enumerate(samples):
        data = base64.b64encode(raw.ljust(9, rng.choice((b"\0", b"0", b"\x81")))).decode()
        data = data[: rng.randrange(12, len(data) + 1)] if len(data) > 12 else data
        label = ("", "RSA ", "ENCRYPTED ", "OPENSSH ")[number % 4]
        lines = [_header(label), data, *([_header(label, "END")] if number % 3 else [])]
        text = "\n".join(lines)
        assert list(private_keys(text))
        for holds, _ in _CHECKS.values():
            holds(text)


def test_hook_redactor_keeps_the_text_around_a_key() -> None:
    pem = _pem(random.Random(_SEED))
    out = post_tool_enforcement.redact_tool_output(f"before\n{pem}\nbetween\n{pem}\nafter")
    assert out == "before\n[REDACTED]\nbetween\n[REDACTED]\nafter"


@pytest.mark.parametrize("label", ["", "RSA "])
def test_hook_redactor_keeps_code_between_header_and_footer_constants(label: str) -> None:
    code = '"\n\ndef load(path):\n    return path.read_text()\n\nEND = "' + _header(label, "END") + '"\n'
    out = post_tool_enforcement.redact_tool_output(f'BEGIN = "{_header(label)}{code}')
    assert out == f'BEGIN = "[REDACTED]{code}'


@pytest.mark.parametrize("label", ["", "RSA ", "OPENSSH "])
@pytest.mark.parametrize(
    "below",
    [
        "DocumentationReference is above",
        "MAINTAINERS\nCONTRIBUTORS\nDockerfile\nLICENSE\nREADME",
        "/opt/build/work/project/src/python3",
        "9f1c2b7ae0d44c1f8e3a9f1c2b7ae0d44c1f8e3a",
        "MIIEvQIBAD\nand the rest of the file follows",
        "Proc-Type: 4,ENCRYPTED\nand the rest of the file follows",
    ],
)
def test_hook_redactor_keeps_text_below_a_header_that_no_key_follows(label: str, below: str) -> None:
    assert post_tool_enforcement.redact_tool_output(f"{_header(label)}\n{below}") == f"[REDACTED]\n{below}"


#: Private keys in the encodings a PEM block can hold: key type, format, encrypted.
_ENCODINGS = {
    "p256-pkcs8": ("p256", PrivateFormat.PKCS8, False),
    "p256-pkcs8-encrypted": ("p256", PrivateFormat.PKCS8, True),
    "p256-sec1": ("p256", PrivateFormat.TraditionalOpenSSL, False),
    "rsa-pkcs8": ("rsa", PrivateFormat.PKCS8, False),
    "rsa-pkcs8-encrypted": ("rsa", PrivateFormat.PKCS8, True),
    "rsa-pkcs1": ("rsa", PrivateFormat.TraditionalOpenSSL, False),
    "rsa-pkcs1-encrypted": ("rsa", PrivateFormat.TraditionalOpenSSL, True),
    "ed25519-openssh": ("ed25519", PrivateFormat.OpenSSH, False),
}


#: What a diff, a log or a config file puts around each line. ``{n}`` is a counter.
_LAYOUTS = [
    pytest.param("{}\n", id="plain"),
    pytest.param("+{}\n", id="diff"),
    pytest.param("    {}\r\n", id="yaml-crlf"),
    pytest.param("10:15:{n} INFO {}\n", id="log"),
    pytest.param('{{"log":"{}\\n","time":"2026-12-22T10:15:{n}Z"}}\n', id="json-log"),
]


@functools.cache
def _generated(name: str) -> str:
    """Return a key that is the same in each run, as a few random ones look like words.

    The data of an encrypted one is random, not a key, as nothing here decrypts it.
    """
    kind, encoding, encrypted = _ENCODINGS[name]
    rng = random.Random(f"{_SEED} {name}")
    if encrypted:
        size = 1232 if kind == "rsa" else 144
        if encoding is PrivateFormat.TraditionalOpenSSL:
            lines = [
                _header("RSA "),
                "Proc-Type: 4,ENCRYPTED",
                f"DEK-Info: AES-256-CBC,{rng.randbytes(16).hex().upper()}",
            ]
            lines += ["", *textwrap.wrap(base64.b64encode(rng.randbytes(size)).decode(), 64), _header("RSA ", "END")]
            return "\n".join(lines)
        # PBES2 with PBKDF2, HMAC-SHA-256 and AES-256-CBC, as OpenSSL writes it.
        mac = _der(0x30, bytes.fromhex("06082a864886f70d02090500"))
        kdf = _der(0x30, _der(4, rng.randbytes(8)) + bytes.fromhex("02020800") + mac)
        cipher = _der(0x30, bytes.fromhex("060960864801650304012a") + _der(4, rng.randbytes(16)))
        scheme = _der(0x30, _der(0x30, bytes.fromhex("06092a864886f70d01050c") + kdf) + cipher)
        algorithm = _der(0x30, bytes.fromhex("06092a864886f70d01050d") + scheme)
        data = base64.b64encode(_der(0x30, algorithm + _der(4, rng.randbytes(size)))).decode()
        return "\n".join([_header("ENCRYPTED "), *textwrap.wrap(data, 64), _header("ENCRYPTED ", "END")])
    if kind == "rsa":
        key = _fixed_rsa_key()
    elif kind == "p256":
        key = ec.derive_private_key(int.from_bytes(rng.randbytes(31)), ec.SECP256R1())
    else:
        key = ed25519.Ed25519PrivateKey.from_private_bytes(rng.randbytes(32))
    with mock.patch("os.urandom", rng.randbytes):  # the check number of an OpenSSH key
        return key.private_bytes(Encoding.PEM, encoding, NoEncryption()).decode().strip()


def _prime(rng: random.Random, bits: int) -> int:
    """Return a prime p of *bits* bits for an RSA key with the exponent 65537."""
    while True:
        number = rng.getrandbits(bits) | 3 << bits - 2 | 1
        if number % 65537 != 1 and all(pow(base, number - 1, number) == 1 for base in (2, 3, 5, 7)):
            return number


@functools.cache
def _fixed_rsa_key() -> rsa.RSAPrivateKey:
    rng = random.Random(_SEED)
    p, q = _prime(rng, 1024), _prime(rng, 1024)
    d = pow(65537, -1, (p - 1) * (q - 1))
    public = rsa.RSAPublicNumbers(65537, p * q)
    return rsa.RSAPrivateNumbers(p, q, d, d % (p - 1), d % (q - 1), pow(q, -1, p), public).private_key()


def _split(pem: str, width: int, *, wrapped: bool) -> tuple[list[str], list[str], str]:
    """Return what is above the base64 of *pem*, its lines and the footer.

    The lines are *width* characters long, or, when *wrapped*, those of *pem*
    broken at that width, as a narrow terminal shows them.
    """
    lines = pem.split("\n")
    start = lines.index("") + 1 if "" in lines else 1
    data = lines[start:-1] if wrapped else ["".join(lines[start:-1])]
    return lines[:start], [part[i : i + width] for part in data for i in range(0, len(part), width)], lines[-1]


def _shown(line: str, lines: list[str], *, whole: bool = False) -> tuple[str, str]:
    """Return *lines* as *line* lays them out, and the same with the key redacted.

    All from the header to the footer of a *whole* key goes. Of any other key the
    fields of an encrypted one, and the empty line below them, stay.
    """
    marked = [part if ": " in part or not part else "[REDACTED]" for part in lines]
    text, want = ("".join(line.format(part, n=n) for n, part in enumerate(shown, 10)) for shown in (lines, marked))
    if whole:
        return text, want[: want.index("[REDACTED]")] + want[want.rindex("[REDACTED]") :]
    # Lines with only white space between them are removed as one.
    return text, re.sub(r"\[REDACTED\](?:\s*\[REDACTED\])+", "[REDACTED]", want)


@pytest.mark.parametrize("name", _ENCODINGS)
@pytest.mark.parametrize("line", _LAYOUTS)
@pytest.mark.parametrize(
    ("width", "wrapped"),
    [(12, False), (24, False), (27, False), (64, False), (100_000, False), (12, True), (30, True)],
)
def test_hook_redactor_removes_a_whole_key(name: str, line: str, width: int, wrapped: bool) -> None:
    above, data, footer = _split(_generated(name), width, wrapped=wrapped)
    text, want = _shown(line, [*above, *data, footer], whole=True)
    text, want = f"before\n{text}exit status 0", f"before\n{want}exit status 0"
    for _ in range(3):
        assert post_tool_enforcement.redact_tool_output(text) == want
        text, want = json.dumps(text), json.dumps(want)


@pytest.mark.parametrize("name", _ENCODINGS)
@pytest.mark.parametrize("line", _LAYOUTS)
@pytest.mark.parametrize("width", [24, 48, 64])
def test_hook_redactor_removes_exactly_the_whole_lines_of_a_cut_off_key(name: str, line: str, width: int) -> None:
    above, data, _ = _split(_generated(name), width, wrapped=False)
    # Two whole lines, or the only one that a short key has.
    text, want = _shown(line, [*above, *[part for part in data if len(part) == width][:2]])
    assert post_tool_enforcement.redact_tool_output(f"{text}exit status 0") == f"{want}exit status 0"


@pytest.mark.parametrize("name", _ENCODINGS)
@pytest.mark.parametrize("width", [16, 20, 24, 36])
@pytest.mark.parametrize("line", ["{}\n", "+{}\n", "\x1b[32m{}\x1b[0m\n"], ids=["plain", "diff", "colour"])
def test_short_lines_of_a_cut_off_key_are_removed(name: str, width: int, line: str) -> None:
    """One of them is not enough to know the key, and a word below it is no part of it.

    What every OpenSSH key starts with is no part of a key when nothing else is there.
    """
    above, data, _ = _split(_generated(name), width, wrapped=False)
    for count, below in itertools.product((1, 2), ("exit status 0", "Done", "SUCCESSFULLY", "+ next")):
        text, want = _shown(line, [*above, *[part for part in data if len(part) == width][:count]])
        if credential_patterns._OPENSSH.startswith(data[0]) and count == 1:
            want = text.replace(above[0], "[REDACTED]")
        assert post_tool_enforcement.redact_tool_output(text + below) == want + below


@pytest.mark.parametrize("label", ["", "OPENSSH "])
@pytest.mark.parametrize("size", range(12, 25))
def test_the_name_of_the_openssh_format_between_a_named_header_and_footer_stays(label: str, size: int) -> None:
    """The rest of the name, or that of a cipher, is below it in a key, whatever stands between its lines."""
    name = credential_patterns._OPENSSH[:size]
    words = "Жди: e\u0301, עברית. EndpointConfiguration2, AESEncryptionKey and " + "B" * 24
    text = f"The format, {_header(label)}\n{name}\n{words}\nExpected {_header(label, 'END')} here."
    assert post_tool_enforcement.redact_tool_output(text) == text.replace(_header(label), "[REDACTED]")
    assert label or _compaction(text).action == "allow"
    above, data, footer = _split(_generated("ed25519-openssh"), size, wrapped=False)
    lines = [above[0], *(line for part in data for line in (part, "worker 2 is ready")), footer]
    for whole in (lines, [json.dumps({"id": f"{n * 7919:x}", "message": line}) for n, line in enumerate(lines)]):
        out = post_tool_enforcement.redact_tool_output(f"{text}\n" + "\n".join(whole))
        assert out.startswith(text.replace(_header(label), "[REDACTED]") + "\n")
        assert not [part for part in data[1:-1] if part in out]


@pytest.mark.parametrize("size", range(12, 25))
def test_a_public_key_below_the_name_of_the_openssh_format_stays(size: int) -> None:
    """The type of a public key stands behind a length, as the cipher of a private one does."""
    rng = random.Random(_SEED)
    keys = (
        ed25519.Ed25519PrivateKey.from_private_bytes(rng.randbytes(32)),
        ec.derive_private_key(int.from_bytes(rng.randbytes(31)), ec.SECP256R1()),
        _fixed_rsa_key(),
    )
    public = [key.public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode() for key in keys]
    name = credential_patterns._OPENSSH[:size]
    text = "\n".join([f"The format, {_header('')}", name, *public, f"Expected {_header('', 'END')} here."])
    assert post_tool_enforcement.redact_tool_output(text) == text.replace(_header(""), "[REDACTED]")
    assert _compaction(text).action == "allow"


@pytest.mark.parametrize(
    "cipher",
    [
        "none",
        "3des-cbc",
        "blowfish-cbc",
        "rijndael-cbc@lysator.liu.se",
        "aes128-cbc",
        "aes256-ctr",
        "aes256-gcm@openssh.com",
        "chacha20-poly1305@openssh.com",
    ],
)
@pytest.mark.parametrize("size", [*range(12, 25), 70])
def test_an_openssh_key_with_any_cipher_and_text_between_its_lines_is_removed(cipher: str, size: int) -> None:
    rng = random.Random(f"{_SEED} {cipher}")
    fields = [
        cipher.encode(),
        b"none" if cipher == "none" else b"bcrypt",
        b"" if cipher == "none" else rng.randbytes(24),
    ]
    raw = b"openssh-key-v1\0" + b"".join(len(field).to_bytes(4) + field for field in fields)
    data = base64.b64encode(raw + (1).to_bytes(4) + rng.randbytes(250)).decode()
    for before in ("", "DEBUG/"):
        lines = [before + data[i : i + size] for i in range(0, len(data), size)]
        text = "\nworker 2 is ready\n".join([_header("OPENSSH "), *lines, _header("OPENSSH ", "END")])
        assert post_tool_enforcement.redact_tool_output(f"above\n{text}\nbelow") == "above\n[REDACTED]\nbelow"


@pytest.mark.parametrize("name", _ENCODINGS)
@pytest.mark.parametrize("record", ["request_id={} msg={}", '{{"id": "{}", "message": "{}"}}', "10:15:59 [{}] {}"])
@pytest.mark.parametrize("digits", [0, 1, 2, 8])
def test_a_cut_off_key_in_records_with_their_own_ids_is_removed(name: str, record: str, digits: int) -> None:
    """The first *digits* IDs have digits only, as one in 40 random ones of 8 characters has."""
    rng = random.Random(_SEED)
    above, data, _ = _split(_generated(name), 64, wrapped=False)
    lines = [*above, *data[:8]]
    first = len(above)
    ids = [f"{rng.randrange(10**7, 10**8)}" if first <= n < first + digits else f"a{n:07x}" for n in range(len(lines))]
    left = post_tool_enforcement.redact_tool_output("\n".join(map(record.format, ids, lines)))
    assert not [line for line in data[:8] if len(line) >= 16 and line in left]


@pytest.mark.parametrize("name", _ENCODINGS)
@pytest.mark.parametrize("width", [24, 64])
@pytest.mark.parametrize("whole", [True, False])
def test_hook_redactor_removes_a_key_from_log_lines_with_much_metadata(name: str, width: int, whole: bool) -> None:
    line = '{{"log":"{}\\n","pod":"' + "api-7c9d8b6f5-" * 60 + '"}}\n'
    above, data, footer = _split(_generated(name), width, wrapped=False)
    shown = [*data, footer] if whole else [part for part in data if len(part) == width]
    text, want = _shown(line, [*above, *shown], whole=whole)
    assert post_tool_enforcement.redact_tool_output(f"{text}exit status 0") == f"{want}exit status 0"


@pytest.mark.parametrize(
    "follower",
    [
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855  key.pem",
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "DocumentationReference2026.py",
        "DocumentationReference" + "A" * 42 + ".py",
        "DocumentationReference_" + "A" * 41,
        "A" * 65,
        "SUCCESS",
        "Done: DocumentationReference2026",
        "",
    ],
)
def test_hook_redactor_keeps_the_text_below_a_cut_off_key(follower: str) -> None:
    text = "\n".join([_header(), *_body(random.Random(_SEED)), follower])
    assert post_tool_enforcement.redact_tool_output(text) == f"[REDACTED]\n{follower}"


def test_a_short_line_of_hexadecimal_digits_is_part_of_a_cut_off_key() -> None:
    """Zero bytes are ``A`` in base64, and an OpenSSH key has many."""
    text = "\n".join(
        [
            _header("OPENSSH "),
            "b3BlbnNzaC1rZXkt",
            "djEAAAAABG5vbmUA",
            "7A16AAAAEAAAAAEA",
            "AAAzAAAAC3NzaC1l",
            "exit status 0",
        ]
    )
    assert post_tool_enforcement.redact_tool_output(text) == "[REDACTED]\nexit status 0"


def test_a_long_word_below_a_cut_off_key_is_taken_for_its_last_line() -> None:
    """Nothing tells the two apart, and a part of a key must not stay."""
    text = "\n".join([_header(), *_body(random.Random(_SEED)), "DocumentationReference", "DocumentationReference"])
    assert post_tool_enforcement.redact_tool_output(text) == "[REDACTED]\nDocumentationReference"


@pytest.mark.parametrize("name", _ENCODINGS)
@pytest.mark.parametrize(
    "other",
    [
        "web_1  | GET /health 200",
        "DEBUG=MIIE",
        "SUCCESS",
        "---",
        "... 14 lines left out ...",
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "Следующий раздел. עברית \u2014 next section e\u0301.",
    ],
)
def test_text_between_a_header_and_its_footer_goes_with_the_key(name: str, other: str) -> None:
    """Text of another writer can stand anywhere in the key, so nothing of a whole key can stay by mistake."""
    lines = _generated(name).split("\n")
    for place in range(1, len(lines)):
        text = "\n".join(["before", *lines[:place], other, *lines[place:], "after"])
        assert post_tool_enforcement.redact_tool_output(text) == "before\n[REDACTED]\nafter"
        decision = _compaction(text)
        assert decision.action == "redacted"
        assert re.sub(r"\[REDACTED:[^\]]*\]", "[REDACTED]", decision.text) == "before\n[REDACTED]\nafter"


@pytest.mark.parametrize("name", ["rsa-pkcs8", "rsa-pkcs1", "rsa-pkcs1-encrypted", "rsa-pkcs8-encrypted"])
@pytest.mark.parametrize(
    "message",
    [
        f"expected {_header('{0}')}",
        f"no {_header('{0}', 'END')} found",
        f"nothing between {_header('{0}')} and {_header('{0}', 'END')}",
        f"BEGIN = '{_header('{0}')}'\nEND = '{_header('{0}', 'END')}'",
    ],
)
def test_a_message_in_a_key_that_names_its_header_or_footer_leaves_nothing(name: str, message: str) -> None:
    lines = _generated(name).split("\n")
    start = lines.index("") + 1 if "" in lines else 1
    own = lines[0].removeprefix(f"{_DASHES}BEGIN ").removesuffix(f"PRIVATE KEY{_DASHES}")
    for label in {own, "", "RSA ", "EC "}:
        for place in range(1, len(lines) - 1):
            text = "\n".join(["before", *lines[:place], message.format(label), *lines[place:], "after"])
            out = post_tool_enforcement.redact_tool_output(text)
            if place > start:
                assert out == "before\n[REDACTED]\nafter"
            # Above the key, the message can stay.
            assert _removed("\n".join(line for line in lines if ": " not in line), out)
            assert _compaction_stops(text, _generated(name))


@pytest.mark.parametrize(
    "record", ["{line}", "+{line}", "10:15:{n} INFO {line}", '{{"id": "{id}", "message": "{line}"}}']
)
@pytest.mark.parametrize("escaped", [False, True])
@pytest.mark.parametrize("other", [[], ["GET /health 200"]])
def test_the_last_line_of_a_key_below_a_named_footer_goes_with_it(record: str, escaped: bool, other: list[str]) -> None:
    """It can have any length, and neither a number nor padding tells it from a word."""
    rng = random.Random(_SEED)
    for size, alphabet in itertools.product(range(1, 65), (string.ascii_letters, string.ascii_letters + string.digits)):
        last = "".join(rng.choices(alphabet, k=size))
        lines = [_header(), *_body(rng), f"no {_header('', 'END')} found", last, *other, _header("", "END")]
        shown = [
            record.format(line=line, n=n, id=uuid.UUID(int=rng.getrandbits(128), version=4))
            for n, line in enumerate(["before", *lines, "after"], 10)
        ]
        text = "\n".join(shown)
        if escaped:
            text = json.dumps(text)
        want = (
            text[: text.index(_header())]
            + "[REDACTED]"
            + text[text.rindex(_header("", "END")) + len(_header("", "END")) :]
        )
        assert post_tool_enforcement.redact_tool_output(text) == want
        assert _compaction(text).action == "redacted"


def test_a_word_between_a_key_and_a_message_that_names_a_footer_stays() -> None:
    """Only a line that looks like the footer, with one word in it, is taken for the end of a key."""
    key = "\n".join([_header(), *_body(random.Random(_SEED)), _header("", "END")])
    text = f"{key}\nSUCCESS\ntwo words\nno {_header('', 'END')} found"
    assert post_tool_enforcement.redact_tool_output(text) == text.replace(key, "[REDACTED]")


@pytest.mark.parametrize("name", _ENCODINGS)
@pytest.mark.parametrize("cut", [False, True])
def test_a_key_that_lost_its_line_breaks_leaves_nothing(name: str, cut: bool) -> None:
    lines = _generated(name).split("\n")
    out = post_tool_enforcement.redact_tool_output("".join(lines[:-1] if cut else lines))
    assert out.startswith("[REDACTED]")
    assert _removed("\n".join(line for line in lines if ": " not in line), out)


@pytest.mark.timeout(20)
def test_many_labels_and_footers_do_not_stall_the_redactor() -> None:
    start = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"
    keys = "".join(f"{_header(f'K{number} ')}\n{start}\n" for number in range(5_000))
    footers = "".join(f"{_header(f'K{number} ', 'END')}\nword\n" for number in range(5_000))
    out = post_tool_enforcement.redact_tool_output(keys + footers + f"{_header('', 'END')}\nword\n" * 10_000)
    assert start not in out


def test_the_footer_of_another_kind_of_key_ends_no_key() -> None:
    key = "\n".join([_header(), *_body(random.Random(_SEED))])
    text = f"{key}\n普通文本, טקסט רגיל, ordinary text\nthe footer is {_header('RSA ', 'END')}"
    assert post_tool_enforcement.redact_tool_output(text) == text.replace(key, "[REDACTED]")
    assert _compaction(text).action == "refused"


@pytest.mark.parametrize("names", [("rsa-pkcs8", "p256-pkcs8"), ("rsa-pkcs1", "p256-sec1")])
@pytest.mark.parametrize("prefixes", [("", ""), ("worker 1: ", "worker 2: "), ("web  | ", "api  | ")])
@pytest.mark.parametrize("swapped", [False, True])
def test_two_keys_printed_at_the_same_time_are_removed_whole(
    names: tuple[str, str], prefixes: tuple[str, str], swapped: bool
) -> None:
    """The longer key goes on below the footer of the shorter one."""
    writers = [
        [prefix + part for part in _generated(name).split("\n")] for prefix, name in zip(prefixes, names, strict=True)
    ]
    if swapped:
        writers.reverse()
    mixed = [line for pair in itertools.zip_longest(*writers) for line in pair if line is not None]
    text = "\n".join(["before", *mixed, "after"])
    want = f"before\n{mixed[0].partition(_DASHES)[0]}[REDACTED]\nafter"
    assert post_tool_enforcement.redact_tool_output(text) == want
    decision = _compaction(text)
    assert decision.action == "redacted"
    assert re.sub(r"(?:\[REDACTED:[^\]]*\])+", "[REDACTED]", decision.text) == want


@pytest.mark.parametrize(
    "names", list(itertools.permutations(["rsa-pkcs8", "rsa-pkcs1", "p256-pkcs8", "p256-sec1"], 2))
)
@pytest.mark.parametrize(
    "record",
    [
        '{{"id": "{id}", "worker": {worker}, "message": "{line}"}}',
        '{{"message": "{line}", "worker": {worker}, "id": "{id}"}}',
        'id={id} worker={worker} msg="{line}"',
        "worker {worker}, record {id}: '{line}'",
        "{id} {line}",
    ],
)
def test_keys_in_log_records_with_an_id_of_their_own_leave_nothing(names: tuple[str, str], record: str) -> None:
    """No two lines start alike, so only the footers tell where the keys end."""
    rng = random.Random(_SEED)
    writers = [_generated(name).split("\n") for name in names]
    for _ in range(5):
        left = [list(lines) for lines in writers]
        records = []
        while any(left):
            worker = rng.choice([index for index, lines in enumerate(left) if lines])
            records.append(record.format(id=_rand(rng, _HEX, 32), worker=worker, line=left[worker].pop(0)))
        text = "\n".join(["before", *records, "after"])
        for out in (post_tool_enforcement.redact_tool_output(text), _compaction(text).text):
            assert out.startswith("before\n")
            assert out.endswith("\nafter")
            assert all(_removed(_generated(name), out) for name in names)


@pytest.mark.parametrize("label", ["", "RSA "])
def test_log_lines_between_a_key_and_a_named_footer_stay(label: str) -> None:
    pem = _pem(random.Random(_SEED), label)
    records = "\n".join(
        f'{{"id": "{number:032x}", "event": "authentication", "state": "SUCCESSFULLY"}}' for number in range(5)
    )
    text = f"expected {_header(label)}\n{pem}\n{records}\nand {_header(label, 'END')}"
    want = text.replace(pem, "[REDACTED]").replace(_header(label), "[REDACTED]")
    assert post_tool_enforcement.redact_tool_output(text) == want


@pytest.mark.parametrize("label", ["", "RSA "])
def test_constants_around_a_key_do_not_take_the_text_between_them(label: str) -> None:
    pem = _pem(random.Random(_SEED), label)
    text = f'BEGIN = "{_header(label)}"\nwidth = 64\nKEY = """\\\n{pem}\n"""\nname = "ci"\nEND = "{_header(label, "END")}"\n'
    want = text.replace(pem, "[REDACTED]").replace(_header(label), "[REDACTED]")
    assert post_tool_enforcement.redact_tool_output(text) == want


@pytest.mark.parametrize("width", [12, 16, 20, 24, 64])
def test_a_public_key_below_a_named_private_key_header_stays(width: int) -> None:
    public = rsa.generate_private_key(65537, 2048).public_key()
    pem = public.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode().strip()
    _, data, footer = _split(pem, width, wrapped=False)
    text = "\n".join([f"expected {_header()}, found", pem.split("\n")[0], *data, footer])
    assert post_tool_enforcement.redact_tool_output(text) == text.replace(_header(), "[REDACTED]")
    assert _compaction(text).action == "allow"


@functools.cache
def _rsa_key(size: int) -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(65537, size)


def _signed(kind: str, key: rsa.RSAPrivateKey | ec.EllipticCurvePrivateKey) -> str:
    """Return a certificate request, a certificate or a revocation list that *key* signed."""
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "example.test")])
    start = datetime.datetime(2026, 12, 22, tzinfo=datetime.UTC)
    end = start + datetime.timedelta(days=1)
    if kind == "request":
        request = x509.CertificateSigningRequestBuilder().subject_name(name)
        return request.sign(key, hashes.SHA256()).public_bytes(Encoding.PEM).decode().strip()
    if kind == "certificate":
        certificate = x509.CertificateBuilder(name, name, key.public_key(), 1, start, end)
        return certificate.sign(key, hashes.SHA256()).public_bytes(Encoding.PEM).decode().strip()
    revoked = x509.CertificateRevocationListBuilder(name, start, end)
    return revoked.sign(key, hashes.SHA256()).public_bytes(Encoding.PEM).decode().strip()


#: The name of RSA-PSS with its parameters, as OpenSSL writes it for SHA-256.
_PSS = bytes.fromhex(
    "304106092a864886f70d01010a3034a00f300d06096086480165030402010500"
    "a11c301a06092a864886f70d010108300d06096086480165030402010500a203020120"
)
#: The curve P-256 with all its numbers, as ``openssl ecparam -param_enc explicit`` writes it.
_CURVE = (
    "MIH3AgEBMCwGByqGSM49AQECIQD/////AAAAAQAAAAAAAAAAAAAAAP///////////////zBbBCD/////AAAAAQAAAAAAAAAA"
    "AAAAAP///////////////AQgWsY12Ko6k+ez671VdpiGvGUdBrDMU7D2O848PifSYEsDFQDEnTYIhucEk2pmeOETnSa3gZ9+"
    "kARBBGsX0fLhLEJH+Lzm5WOkQPJ3A32BLeszoPShOUXYmMKWT+NC4v4af5uO5+tKfA+eFivOM1drMV7Oy7ZAaDe/UfUCIQD/"
    "////AAAAAP//////////vOb6racXnoTzucrC/GMlUQIBAQ=="
)


def _der(tag: int, body: bytes) -> bytes:
    size = len(body)
    length = size.to_bytes((size.bit_length() + 7) // 8)
    return bytes([tag, size] if size < 0x80 else [tag, 0x80 + len(length), *length]) + body


def _public(kind: str, key: rsa.RSAPrivateKey) -> str:
    """Return a public key in the usual form or for RSA-PSS only, or the parameters of a curve."""
    public = key.public_key()
    if kind == "public key":
        return public.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode().strip()
    data, name = _CURVE, "EC PARAMETERS"
    if kind == "RSA-PSS public key":
        bits = _der(3, b"\0" + public.public_bytes(Encoding.DER, PublicFormat.PKCS1))
        data, name = base64.b64encode(_der(0x30, _PSS + bits)).decode(), "PUBLIC KEY"
    return "\n".join([f"{_DASHES}BEGIN {name}{_DASHES}", *textwrap.wrap(data, 64), f"{_DASHES}END {name}{_DASHES}"])


@pytest.mark.parametrize("kind", ["request", "certificate", "revocation list"])
@pytest.mark.parametrize("size", [0, 2048, 4096], ids=["p256", "rsa2048", "rsa4096"])
@pytest.mark.parametrize("width", [12, 16, 20, 24, 32, 48, 64, 76])
def test_a_signed_public_file_below_a_named_private_key_header_stays(kind: str, size: int, width: int) -> None:
    """Each has a version number and an algorithm near its start, as a private key does."""
    pem = _signed(kind, _rsa_key(size) if size else ec.generate_private_key(ec.SECP256R1()))
    _, data, footer = _split(pem, width, wrapped=False)
    for label in ("", "RSA ", "ENCRYPTED "):
        text = "\n".join([f"expected {_header(label)}, found", pem.split("\n")[0], *data, footer])
        assert post_tool_enforcement.redact_tool_output(text) == text.replace(_header(label), "[REDACTED]")
        # A labelled header alone stops the compaction, as before.
        assert label or _compaction(text).action == "allow"


@pytest.mark.parametrize(
    "kind", ["public key", "RSA-PSS public key", "curve parameters", "request", "certificate", "revocation list"]
)
@pytest.mark.parametrize("width", [12, 16, 20, 24, 32, 64])
def test_a_public_file_in_records_with_their_own_ids_stays(kind: str, width: int) -> None:
    """No two lines have the same text before them, so each is judged by what it shows."""
    key = _rsa_key(2048)
    pem = _signed(kind, key) if kind in {"request", "certificate", "revocation list"} else _public(kind, key)
    _, data, footer = _split(pem, width, wrapped=False)
    rng = random.Random(_SEED)
    for label in ("", "RSA ", "ENCRYPTED "):
        lines = [f"expected {_header(label)}, found", pem.split("\n")[0], *data, footer]
        text = "\n".join(json.dumps({"id": _rand(rng, _HEX, 32), "message": line}) for line in lines)
        assert post_tool_enforcement.redact_tool_output(text) == text.replace(_header(label), "[REDACTED]")
        assert label or _compaction(text).action == "allow"


#: How the names of signature algorithms are written, with the kind of key that signs.
_SIGNATURES = {
    "ed25519": bytes.fromhex("300506032b6570"),
    "p256": bytes.fromhex("300a06082a8648ce3d040302"),
    "rsa2048": bytes.fromhex("300d06092a864886f70d01010b0500"),
    "rsa-pss": _PSS,
}


def _bundle(kind: str, signature: str, serial: int, pad: int, *, version: int = 1, named: int = 24) -> str:
    """Return PKCS #7 data with two certificates, or a revocation list and one of them.

    A certificate of version 1 does not say so: its body starts with the serial
    number and an algorithm. *pad* moves the second file by that many bytes, and
    *named* is how long the name of the issuer of the list is.
    """
    keys = {
        "ed25519": ed25519.Ed25519PrivateKey.from_private_bytes(bytes(32)),
        "p256": ec.derive_private_key(1, ec.SECP256R1()),
    }
    public = keys.get(signature, _rsa_key(2048)).public_key()
    algorithm, number = _SIGNATURES[signature], bytes([2, 1, serial])
    if version == 3:
        number = b"\xa0\3\2\1\2" + number
    issuer, subject = (
        _der(0x30, _der(0x31, _der(0x30, bytes.fromhex("0603550403") + _der(12, b"a" * size)))) for size in (pad, named)
    )
    dates = [_der(23, day) for day in (b"261222000000Z", b"261223000000Z")]
    signed = algorithm + _der(3, bytes(65))
    body = number + algorithm + issuer + _der(0x30, b"".join(dates)) + subject
    body += public.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    certificate = _der(0x30, _der(0x30, body) + signed)
    revoked = _der(0x30, _der(0x30, b"\2\1\1" + algorithm + subject + b"".join(dates)) + signed)
    files = _der(0xA0, certificate * 2) if kind == "certificates" else _der(0xA0, certificate) + _der(0xA1, revoked)
    content = _der(0x30, b"\2\1\1\x31\0" + _der(0x30, bytes.fromhex("06092a864886f70d010701")) + files + b"\x31\0")
    data = base64.b64encode(_der(0x30, bytes.fromhex("06092a864886f70d010702") + _der(0xA0, content))).decode()
    return "\n".join([f"{_DASHES}BEGIN PKCS7{_DASHES}", *textwrap.wrap(data, 64), f"{_DASHES}END PKCS7{_DASHES}"])


@pytest.mark.parametrize("kind", ["certificates", "revocation list"])
@pytest.mark.parametrize("signature", _SIGNATURES)
@pytest.mark.parametrize("width", [12, 16, 20, 32, 64, 76])
def test_a_bundle_below_a_named_private_key_header_stays(kind: str, signature: str, width: int) -> None:
    """A file inside can start anywhere in a line, and what the line shows of it can look like a key."""
    rng = random.Random(_SEED)
    for serial, pad in itertools.product((0, 1), range(1, width * 3 // 4 + 1)):
        pem = _bundle(kind, signature, serial, pad)
        _, data, footer = _split(pem, width, wrapped=False)
        lines = [f"expected {_header()}, found", pem.split("\n")[0], *data, footer]
        records = [json.dumps({"id": _rand(rng, _HEX, 32), "message": line}) for line in lines]
        for text in ("\n".join(lines), "\n".join(records)):
            assert post_tool_enforcement.redact_tool_output(text) == text.replace(_header(), "[REDACTED]")
        assert _compaction("\n".join(records)).action == "allow"


@pytest.mark.parametrize("kind", ["certificates", "revocation list"])
@pytest.mark.parametrize("signature", _SIGNATURES)
@pytest.mark.parametrize("width", [12, 16, 20, 24, 28, 32, 48, 64, 76, credential_patterns._ENOUGH])
def test_a_bundle_between_a_named_header_and_footer_stays(kind: str, signature: str, width: int) -> None:
    """The line where a file inside starts can look like a key, but the lines below it do not."""
    for serial, pad in itertools.product((0, 1), range(1, width * 3 // 4 + 1)):
        pem = _bundle(kind, signature, serial, pad)
        _, data, footer = _split(pem, width, wrapped=False)
        bundle = "\n".join([pem.split("\n")[0], *data, footer])
        text = f"expected {_header()}, found\n{bundle}\nexpected {_header(edge='END')}"
        assert bundle in post_tool_enforcement.redact_tool_output(text)
        assert _compaction(text).action == "allow"


@pytest.mark.parametrize("size", credential_patterns._WITH_PUBLIC_KEY)
@pytest.mark.parametrize("width", [12, 16, 20, 24, 64])
def test_a_revocation_list_as_long_as_a_key_stays(size: int, width: int) -> None:
    """Its first line can be the same as that of a key, so the lines below it count, whatever ID each has."""
    rng = random.Random(_SEED)
    for pad in range(1, width * 3 // 4 + 1):
        pem = _bundle("revocation list", "ed25519", 3, pad, version=3, named=size - 53)
        assert bytes([0x30, *([size] if size < 0x80 else [0x81, size]), 2, 1, 1, 0x30, 5]) in base64.b64decode(
            "".join(pem.split("\n")[1:-1])
        )
        _, data, footer = _split(pem, width, wrapped=False)
        lines = [f"expected {_header()}, found", pem.split("\n")[0], *data, footer]
        ids = [str(uuid.UUID(int=rng.getrandbits(128), version=4)) for _ in lines]
        short = [f"{rng.getrandbits(32):08x}" for _ in lines]
        # An ID can have digits only, here where something in the bundle can start.
        starts = map(credential_patterns._KEY_START.search, lines)
        digits = ["48213907" if start else own for own, start in zip(short, starts, strict=True)]
        for own in (ids, short, digits):
            text = "\n".join(json.dumps({"id": one, "message": line}) for one, line in zip(own, lines, strict=True))
            assert post_tool_enforcement.redact_tool_output(text) == text.replace(_header(), "[REDACTED]")
            assert _compaction(text).action == "allow"


@pytest.mark.parametrize(("name", "size"), [("6e", 32), ("70", 32), ("6f", 56), ("71", 57)])
@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("width", [12, 16, 20, 64])
def test_the_first_line_of_a_key_with_its_public_key_is_removed(
    name: str, size: int, wrapped: bool, width: int
) -> None:
    """Such a key has version 1, as a revocation list does."""
    bits = b"\0" + bytes(range(size))
    public = _der(0xA1, _der(3, bits)) if wrapped else _der(0x81, bits)
    body = b"\2\1\1" + _der(0x30, _der(6, bytes.fromhex(f"2b65{name}"))) + _der(4, _der(4, bytes(range(size)))) + public
    line = base64.b64encode(_der(0x30, body)).decode()[:width]
    records = [json.dumps({"id": f"{number:032x}", "message": text}) for number, text in enumerate([_header(), line])]
    want = "\n".join(records).replace(_header(), "[REDACTED]").replace(line, "[REDACTED]")
    assert post_tool_enforcement.redact_tool_output("\n".join(records)) == want


@pytest.mark.parametrize("label", ["", "RSA "])
def test_an_allowed_key_does_not_let_another_secret_inside_pass(label: str) -> None:
    lines = _pem(random.Random(_SEED), label).split("\n")
    other = "AK" + "IA" + "Z" * 16
    text = "\n".join([*lines[:2], f"worker 2 got {other}", *lines[2:]])
    config = sensitive_gate.GateConfig(allow=("content.pem-private-key",))
    decision = sensitive_gate.scan_for_sensitive_content(text, config=config)
    assert decision.action == "redacted"
    assert re.sub(r"\[REDACTED:[^\]]*\]", other, decision.text) == text
    assert [f.rule_id for f in decision.findings] == ["content.aws-access-key"]
    assert [f.rule_id for f in decision.suppressed] == ["content.pem-private-key"]


def test_an_allowlist_entry_for_a_block_covers_the_key_inside_it() -> None:
    """The block of a labelled key starts at the first header that names one."""
    text = f"expected {_header('RSA ')}, found:\n{_pem(random.Random(_SEED), 'RSA ')}"
    (block,) = _compaction(text).findings
    config = sensitive_gate.GateConfig(allow=(f"{block.rule_id}:{block.span_hash[:8]}",))
    assert sensitive_gate.scan_for_sensitive_content(text, config=config).action == "allow"


@pytest.mark.parametrize("label", ["", "RSA "])
def test_an_allowlist_entry_for_a_key_with_its_footer_named_inside_counts(label: str) -> None:
    lines = _pem(random.Random(_SEED), label).split("\n")
    text = "\n".join(["found", *lines[:2], f"waiting for {_header(label, 'END')}", *lines[2:]])
    (key,) = _compaction(text).findings
    assert (key.start, key.end) == (len("found\n"), len(text))
    config = sensitive_gate.GateConfig(allow=(f"{key.rule_id}:{key.span_hash[:8]}",))
    decision = sensitive_gate.scan_for_sensitive_content(text, config=config)
    assert decision.action == "allow"
    assert decision.suppressed == (key,)


def test_an_allowed_secret_that_two_rules_find_passes() -> None:
    text = "DEPLOY_TOKEN=" + _FAMILIES["anthropic"](random.Random(_SEED))
    assert len(sensitive_gate._collect_raw_findings(text, sensitive_gate.GateConfig())) == 2
    config = sensitive_gate.GateConfig(allow=("content.anthropic-key",))
    assert sensitive_gate.scan_for_sensitive_content(text, config=config).action == "allow"


def test_compaction_gate_hides_and_reports_all_of_two_secrets_that_overlap() -> None:
    config = sensitive_gate.GateConfig(extra_deny=("bcd", "cd", "cde"))
    decision = sensitive_gate.scan_for_sensitive_content("abcdef", config=config)
    assert re.sub(r"\[REDACTED:[^\]]*\]", "[REDACTED]", decision.text) == "a[REDACTED][REDACTED]f"
    assert ["abcdef"[found.start : found.end] for found in decision.findings] == ["bcd", "cde"]
    assert [found.span_hash for found in decision.findings] == [
        hashlib.sha256(part).hexdigest() for part in (b"bcd", b"cde")
    ]


@pytest.mark.parametrize("name", ["openai_project", "anthropic", "plain key"])
@pytest.mark.parametrize("pattern", ["{key}", "deploy: {key}", "(?s){key}.*"], ids=["same", "wider", "open end"])
@pytest.mark.parametrize("whole_rule", [True, False])
def test_an_allowlist_entry_for_a_pattern_of_the_operator_still_counts(
    name: str, pattern: str, whole_rule: bool
) -> None:
    """The gate now finds these keys itself, but what the operator allowed stays allowed."""
    rng = random.Random(_SEED)
    key = _pem(rng) if name == "plain key" else _FAMILIES[name](rng)
    shape = {
        "openai_project": "sk-proj-[A-Za-z0-9_-]+",
        "anthropic": "xsk-ant-[A-Za-z0-9_-]+",
        "plain key": f"{_header()}.*?{_header('', 'END')}",
    }[name]
    key = f"x{key}" if name == "anthropic" else key  # the rule from before wants a word break
    rule = pattern.format(key=f"(?s:{shape})")
    text = f"the fixture, deploy: {key} and more"
    config = sensitive_gate.GateConfig(extra_deny=(rule,))
    (found,) = sensitive_gate.scan_for_sensitive_content(text, config=config).findings
    assert found.rule_id.startswith("extra.")
    entry = found.rule_id if whole_rule else f"{found.rule_id}:{found.span_hash[:8]}"
    config = sensitive_gate.GateConfig(extra_deny=(rule,), allow=(entry,))
    assert sensitive_gate.scan_for_sensitive_content(text, config=config).action == "allow"
    assert _compaction(text).action == "redacted"


def test_half_an_emoji_between_the_lines_of_a_key_is_no_error() -> None:
    """A log cut by UTF-16 length can end in one, and JSON carries it."""
    lines = _pem(random.Random(_SEED)).split("\n")
    text = "\n".join([*lines[:2], json.loads('"build status: \\ud83d"'), *lines[2:]])
    assert _compaction(text).action == "redacted"
    assert post_tool_enforcement.redact_tool_output(text) == "[REDACTED]"


@pytest.mark.timeout(20)
@pytest.mark.parametrize("line", ["{}\n", "{} "])
def test_many_open_headers_do_not_stall_the_redactor(line: str) -> None:
    text = line.format(_header()) * 10_000 + "no key here\n" + line.format(_header("", "END")) * 10_000
    out = post_tool_enforcement.redact_tool_output(text)
    assert out == text.replace(_header(), "[REDACTED]")


@pytest.mark.parametrize(
    "data",
    [
        "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEA",  # a public key
        "MIIDdzCCAl+gAwIBAgIEAgAAuTANBgkqhkiG9w0BAQUF",  # a certificate
        "MI0AAAAAAAAAAAAAAAAAAgEAAAAAAAAAAAAAAAAAAAAA",  # the fields end with the first 18 bytes
    ],
)
def test_other_base64_below_a_header_stays(data: str) -> None:
    text = f'{{"note": "never paste {_header()} here", "data": "{data}"}}'
    assert post_tool_enforcement.redact_tool_output(text) == text.replace(_header(), "[REDACTED]")
    assert _compaction(text).action == "allow"


@pytest.mark.parametrize("cut", [16, 24, 40, 63])
def test_hook_redactor_removes_the_last_line_that_is_cut_off_too(cut: int) -> None:
    text = "\n".join([_header(), *_body(random.Random(_SEED))])[: cut - 64]
    assert post_tool_enforcement.redact_tool_output(f"{text}... [truncated]") == "[REDACTED]... [truncated]"


@pytest.mark.timeout(20)
@pytest.mark.parametrize("fields", ["", "Proc-Type: 4,ENCRYPTED\nDEK-Info: DES-EDE3-CBC,0011223344556677\n"])
def test_a_line_prefix_of_many_numbers_does_not_stall_the_redactor(fields: str) -> None:
    """One long number below such a prefix must not be tried in every possible split."""
    key = _body(random.Random(_SEED), lines=1)[0]
    below = f"{'1' * 80} {key}"
    text = f"{_header()}\n{'1 ' * 38}{fields}{below if fields else key}\n{below}"
    assert post_tool_enforcement.redact_tool_output(text).startswith("[REDACTED]")


@pytest.mark.timeout(20)
def test_many_spaces_before_a_key_do_not_stall_the_redactor() -> None:
    lines = _pem(random.Random(_SEED)).split("\n")
    text = "\n".join([lines[0], *(" " * 20_000 + line for line in lines[1:-1])])
    assert not [line for line in lines[1:-1] if line in post_tool_enforcement.redact_tool_output(text)]


@pytest.mark.timeout(20)
@pytest.mark.parametrize("last", ["", "END"])
def test_a_long_line_before_a_key_does_not_stall_the_redactor(last: str) -> None:
    """No line below has room for that text, so no pattern is made of it."""
    data = _body(random.Random(_SEED), lines=1)[0]
    footer = [_header().replace("BEGIN", last)] * 2 if last else []
    text = "\n".join([_header(), "x " * 2_000_000 + data, *footer])
    begin = time.process_time()
    assert data not in post_tool_enforcement.redact_tool_output(text)
    assert time.process_time() - begin < 7  # less than 1 s, and 15 s when a pattern is made of it


@pytest.mark.timeout(20)
def test_a_long_key_far_below_its_header_does_not_stall_the_redactor() -> None:
    """The text above the key must not be read again for each of its lines."""
    above = "\n".join(f"request {n} done" for n in range(10_000))
    data = _body(random.Random(_SEED), lines=4_000)
    text = "\n".join([_header(), above, *data])
    assert post_tool_enforcement.redact_tool_output(text) == f"[REDACTED]\n{above}\n[REDACTED]"


def test_hook_redactor_hides_all_of_two_secrets_that_overlap(monkeypatch: pytest.MonkeyPatch) -> None:
    patterns = [("first", re.compile("bcd")), ("second", re.compile("cde"))]
    for order in (patterns, patterns[::-1]):
        monkeypatch.setattr(post_tool_enforcement, "_OUTPUT_SECRET_PATTERNS", order)
        assert post_tool_enforcement.redact_tool_output("abcdef") == "a[REDACTED]f"


@pytest.mark.parametrize("placeholder", ["YOUR-KEY-GOES-HERE", "YOUR_API_KEY_HERE"])
@pytest.mark.parametrize("check", ["merge_gate", "janitor", "hook_redactor"])
def test_a_placeholder_in_capitals_is_no_key(check: str, placeholder: str) -> None:
    assert not _CHECKS[check][0](f"export SETTING=sk-ant-api03-{placeholder}")


@pytest.mark.parametrize("first", ["anthropic", "openai_project"])
@pytest.mark.parametrize("second", ["anthropic", "openai_project", ""])
@pytest.mark.parametrize("check", _CHECKS)
def test_a_key_with_more_text_directly_behind_it_is_caught(check: str, first: str, second: str) -> None:
    rng = random.Random(_SEED)
    keys = [_FAMILIES[first](rng), _FAMILIES[second](rng) if second else "_v2"]
    text = "export DEPLOY_TOKEN=" + "".join(keys)
    if not second:
        keys.pop()
    assert all(_CHECKS[check][1](text, key) for key in keys)
    # A check that only holds the text says nothing about the second key.
    patterns = (credential_patterns.ANTHROPIC_KEY, credential_patterns.OPENAI_PROJECT_KEY)
    assert sorted(hit[0] for pattern in patterns for hit in pattern.finditer(text)) == sorted(keys)


@pytest.mark.parametrize("family", _FAMILIES)
def test_exactly_the_key_is_removed_from_a_sentence(family: str) -> None:
    key = _FAMILIES[family](random.Random(_SEED))
    assert post_tool_enforcement.redact_tool_output(f"use {key} for now") == "use [REDACTED] for now"
    before, after = _compaction(f"use {key} for now").text.split("[REDACTED")
    assert (before, after.partition("]")[2]) == ("use ", " for now")


@pytest.mark.parametrize("family", ["anthropic", "openai_project"])
@pytest.mark.parametrize("suffix", ["_v2", "-old", "abc"])
def test_text_directly_behind_a_key_stays(family: str, suffix: str) -> None:
    key = _FAMILIES[family](random.Random(_SEED))
    assert post_tool_enforcement.redact_tool_output(f"slot {key}{suffix} is free") == f"slot [REDACTED]{suffix} is free"


def _openai_key(size: int, rng: random.Random, after: int = 0) -> str:
    """Return a key with *size* characters before the marker and as many, or *after*, behind it."""
    return "sk-" + "proj-" + _rand(rng, _URL, size) + "T3Blb" + "kFJ" + _rand(rng, _URL, after or size)


@pytest.mark.parametrize(("before", "after"), [(58, 74), (74, 58)])
def test_an_openai_key_with_parts_of_two_lengths_is_removed_whole(before: int, after: int) -> None:
    key = _openai_key(before, random.Random(_SEED), after)
    assert post_tool_enforcement.redact_tool_output(f"use {key} for now") == "use [REDACTED] for now"


@pytest.mark.parametrize("size", [20, 58, 74])
def test_openai_project_key_is_removed_whole(size: int) -> None:
    key = _openai_key(size, random.Random(_SEED))
    assert post_tool_enforcement.redact_tool_output(f"use {key} for now") == "use [REDACTED] for now"
    # Text such as ``_backup`` is in the alphabet of a key.
    assert post_tool_enforcement.redact_tool_output(f"dir {key}_backup: x") == "dir [REDACTED]_backup: x"
    assert _compaction(f"dir {key}_backup: x").text.endswith("]_backup: x")


_NAMES = ("_backup_of_production_db", "-OLD-KEY-OF-PROD-2026", "_v2_2026_12_24_eu", "_example_of_a_test_key")


@pytest.mark.parametrize("name", _NAMES)
@pytest.mark.parametrize("size", [20, 74])
def test_a_long_name_directly_behind_an_openai_key_stays(size: int, name: str) -> None:
    key = _openai_key(size, random.Random(_SEED))
    assert post_tool_enforcement.redact_tool_output(f"dir {key}{name}: x") == f"dir [REDACTED]{name}: x"
    assert _compaction(f"dir {key}{name}: x").text.endswith(f"]{name}: x")


@pytest.mark.parametrize("name", _NAMES)
def test_what_can_be_the_rest_of_a_longer_openai_key_goes_with_it(name: str) -> None:
    """Behind 58 characters, 16 more can be the end of one of 74, and no part of a word is left alone."""
    key = _openai_key(58, random.Random(_SEED))
    assert post_tool_enforcement.redact_tool_output(f"dir {key}{name}: x") == "dir [REDACTED]: x"
    assert _compaction(f"dir {key}{name}: x").text.endswith("]: x")
    assert [hit.rule for hit in pii_output_gate.scan_text(f"dir {key}{name}: x")] == ["openai_project_key"]


@pytest.mark.parametrize("end", ["_abcdefghijklmno", "-ABCDEFGHIJKLMNO", "_2026_12_24_1011"])
def test_the_end_of_an_openai_key_that_looks_like_a_name_is_hidden(end: str) -> None:
    key = _openai_key(74, random.Random(_SEED))[: -len(end)] + end
    text = f"the worker printed {key} before it failed"
    for out in (post_tool_enforcement.redact_tool_output(text), _compaction(text).text):
        assert end[-4:] not in out
    assert end[1:5] not in pii_output_gate.format_findings(pii_output_gate.scan_text(text))
    assert incident_synthesizer._redact(text) == "the worker printed *** before it failed"


def test_a_row_of_openai_keys_does_not_take_quadratic_time() -> None:
    row = _openai_key(58, random.Random(_SEED)) * 8000
    begin = time.perf_counter()
    whole = post_tool_enforcement.redact_tool_output(row) == "[REDACTED]" * 8000
    assert whole  # not compared in the assertion, which would explain a difference for minutes
    assert time.perf_counter() - begin < 10  # below 1 s


@pytest.mark.parametrize("separator", [" ", ",", "|", '", "', "\t", " or "])
def test_merge_gate_report_shows_no_part_of_a_neighbouring_key(separator: str) -> None:
    rng = random.Random(_SEED)
    keys = [_FAMILIES[family](rng) for family in ("anthropic", "openai_project")]
    report = pii_output_gate.format_findings(pii_output_gate.scan_text(separator.join(keys)))
    # The prefix is the same in every key, so it is no part of the secret.
    assert not any(key[i : i + 4] in report for key in keys for i in range(13, len(key) - 3))


@pytest.mark.parametrize(
    "layout",
    ["{h}\n{b}", "+{h}\n+{b}", "-{h}\n-{b}", "  1 | {h}\n  2 | {b}", "10:15:02 INFO {h}\n10:15:02 INFO {b}", "{h}{b}"],
)
@pytest.mark.parametrize("escaped", [False, True])
def test_compaction_gate_refuses_a_plain_header_key_without_a_footer(layout: str, escaped: bool) -> None:
    text = layout.format(h=_header(), b=_body(random.Random(_SEED))[0])
    assert _compaction(json.dumps(text) if escaped else text).action == "refused"


@pytest.mark.parametrize("space", [" ", "  ", "\t"])
@pytest.mark.parametrize("label", ["", "RSA", "EC", "OPENSSH", "ENCRYPTED"])
def test_compaction_gate_refuses_a_cut_off_key_with_any_space_in_its_header(label: str, space: str) -> None:
    header = f"{_DASHES}BEGIN{space}{label + space if label else ''}PRIVATE KEY{_DASHES}"
    body = _body(random.Random(_SEED), f"{label} " if label else "")
    decision = _compaction("\n".join(["before", header, *body]))
    assert decision.action == "refused"
    assert [finding.rule_id for finding in decision.findings] == ["content.pem-unterminated"]


@pytest.mark.parametrize(
    "mention",
    [
        "The scan looks for `{h}` since commit " + "9f1c2b7ae0d44c1f8e3a" * 2 + ".",
        "grep for '{h}' in src/bernstein/core/security/credential_patterns.py",
        "Match {h}, see https://docs.internal.test/security/privateKeyDetectionAndRedactionRules",
        "if '{h}' in text:\n    raise MCPServerCredentialsLeakedInTranscriptError(path)",
    ],
)
def test_compaction_gate_allows_text_that_only_names_the_plain_header(mention: str) -> None:
    assert _compaction(mention.format(h=_header())).action == "allow"


@pytest.mark.parametrize(
    "generate",
    [
        pytest.param(lambda: rsa.generate_private_key(65537, 2048), id="rsa"),
        pytest.param(lambda: ec.generate_private_key(ec.SECP256R1()), id="p256"),
        pytest.param(lambda: ec.generate_private_key(ec.SECP384R1()), id="p384"),
        pytest.param(lambda: ec.generate_private_key(ec.SECP521R1()), id="p521"),
        pytest.param(ed25519.Ed25519PrivateKey.generate, id="ed25519"),
        pytest.param(ed448.Ed448PrivateKey.generate, id="ed448"),
        pytest.param(x25519.X25519PrivateKey.generate, id="x25519"),
    ],
)
def test_compaction_gate_recognises_generated_pkcs8_keys(generate: Callable[[], rsa.RSAPrivateKey]) -> None:
    pem = generate().private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode().strip()
    whole = _compaction(f"before\n{pem}\nafter")
    assert whole.action == "redacted"
    assert _removed(pem, whole.text)
    assert _compaction("\n".join(pem.split("\n")[:2])).action == "refused"


def test_a_key_without_a_footer_stops_before_the_next_header() -> None:
    """Without that stop, many headers and no footer would take quadratic time."""
    pem = _pem(random.Random(_SEED))
    cut_off = "\n".join(pem.split("\n")[:2])
    text = f"{cut_off}\n{pem}"
    assert [(k.whole, [text[a:b] for a, b in k.spans]) for k in private_keys(text)] == [
        (False, [cut_off]),
        (True, [pem]),
    ]


@pytest.mark.parametrize("line_break", ["\n", "\r\n", r"\n", r"\r\n", r"\\n"])
def test_a_line_starts_behind_the_last_break_before_it(line_break: str) -> None:
    header = _header()
    text = line_break.join((header, "one", "two"))
    for start in range(len(header), len(text) + 1):
        passed = [found.end() for found in credential_patterns._LINE_BREAK.finditer(text, len(header), start)]
        assert credential_patterns._line_start(text, len(header), start) == max([len(header), *passed])


def test_many_starts_below_one_header_do_not_take_quadratic_time() -> None:
    """Each start is read once to the line above it, not to the header."""
    text = f"{_header()}\n" + "MIIEvQIBADAN\n" * 8000
    begin = time.perf_counter()
    assert len(list(private_keys(text))) == 1
    assert time.perf_counter() - begin < 10  # 0.05 s, and 30 s when it looks from the header down


@pytest.mark.parametrize("words", ["MIIEvQIBADAN ", "MIIEvQIBADAN x1 ", "MIIEvQIBADAN", "MIIFHDBOBgkq "])
@pytest.mark.parametrize("label", ["", "ENCRYPTED "])
def test_many_starts_on_one_line_do_not_take_quadratic_time(words: str, label: str) -> None:
    """Only the first word on a line is read together with the lines below."""
    text = "\n".join([_header(label), words * 8000, words * 8000, _header(label, "END")])
    begin = time.perf_counter()
    assert len(list(private_keys(text))) == 1
    assert time.perf_counter() - begin < 10  # under 1 s, and minutes when each start is read


def test_compaction_gate_keeps_its_wider_anthropic_rule_and_span() -> None:
    decision = _compaction("sk-" + "ant-" + string.ascii_lowercase + "-")
    assert decision.action == "redacted"
    assert decision.text.endswith("]-")


@pytest.mark.parametrize("family", _FAMILIES)
def test_incident_redaction_masks_what_the_merge_gate_holds(family: str) -> None:
    """The synthesizer drops a case the gate still flags, so each format is masked first."""
    secret = _FAMILIES[family](random.Random(_SEED))
    redacted = incident_synthesizer._redact(f"the worker printed {secret} before it failed")
    assert redacted == "the worker printed *** before it failed"


@pytest.mark.parametrize("family", ["anthropic", "openai_project"])
@pytest.mark.parametrize("parts", [("123", "45", "6789"), ("202", "555", "0143")], ids=["ssn", "phone"])
def test_incident_redaction_drops_a_key_that_another_pattern_masks_in_part(family: str, parts: tuple[str, ...]) -> None:
    digits = f"-{'-'.join(parts)}-"
    secret = _FAMILIES[family](random.Random(_SEED))
    secret = secret[:30] + digits + secret[30 + len(digits) :]
    assert any(finding.block_merge for finding in pii_output_gate.scan_text(secret))
    assert incident_synthesizer._redact(f"the worker printed {secret} before it failed") is None


_FIELD_LINES = ("Proc-Type: 4,ENCRYPTED", f"DEK-Info: AES-128-CBC,{'0A' * 16}", "")
_LOG_LINE = "2026-12-24 10:11:12 INFO worker heartbeat ok"

#: name -> what follows the header of a key inside another block, from the lines of that key.
_INNER_KEYS: dict[str, Callable[[list[str]], list[str]]] = {
    "whole": lambda key: [*key, _header("EC ", "END")],
    "cut off": lambda key: key,
    "broken by a log line": lambda key: [*key[:2], _LOG_LINE, *key[2:]],
    "broken by an empty line": lambda key: [*key[:2], "", *key[2:]],
    "names its footer": lambda key: [*key[:2], f"saw {_header('EC ', 'END')}", *key[2:]],
    "short first line": lambda key: [key[0][:16], _LOG_LINE, *key[1:]],
    "log line below its fields": lambda key: [*_FIELD_LINES, _LOG_LINE, *key[1:]],
    "footer named above its first line": lambda key: [f"saw {_header('EC ', 'END')}", *key],
}


@pytest.mark.parametrize("inside", list(_INNER_KEYS))
@pytest.mark.parametrize("outer", ["", "RSA "])
def test_an_allowed_key_does_not_let_another_one_inside_it_pass(outer: str, inside: str) -> None:
    rng = random.Random(_SEED)
    key = _body(rng, "EC ", lines=4)
    start = "MC4CAQAwBQYDK2VwBCIEI" if not outer else "MIIEpAIBAAKCAQEA"
    lines = [_header("EC "), *_INNER_KEYS[inside](key)]
    text = "\n".join([_header(outer), start + _rand(rng, _B64, 43), *lines, _header(outer, "END")])
    allow = f"content.pem-private-key:{hashlib.sha256(text.encode()).hexdigest()[:8]}"
    decision = sensitive_gate.scan_for_sensitive_content(text, config=sensitive_gate.GateConfig(allow=(allow,)))
    assert [hit.rule_id for hit in decision.suppressed] == ["content.pem-private-key"]
    if _header("EC ", "END") not in text:  # lines of the inner key can stand anywhere
        assert decision.action == "refused"
        return
    assert decision.action == "redacted"
    assert not any(line in decision.text for line in key[1:])


@pytest.mark.parametrize("prefixes", [("", ""), ("worker 1: ", "worker 2: ")])
@pytest.mark.parametrize("nested", [False, True])
def test_a_cut_off_key_that_goes_on_below_the_footer_of_another_one(nested: bool, prefixes: tuple[str, str]) -> None:
    """The rest of it stands alone there, and only the lines above tell that it is a key."""
    rng = random.Random(_SEED)
    key = [f"{prefixes[0]}{line}" for line in (_header("RSA "), *_body(rng, "RSA ", lines=5))]
    first = f"{prefixes[1]}{_header()}"
    rest = [f"{prefixes[1]}MC4CAQAwBQYDK2VwBCIEI{_rand(rng, _B64, 43)}", f"{prefixes[1]}{_header(edge='END')}"]
    lines = [*key[:2], first, *rest, *key[2:]] if nested else [first, *key[:2], *rest, *key[2:]]
    text = "\n".join(["before", *lines, "after"])
    out = post_tool_enforcement.redact_tool_output(text)
    assert not any(line.removeprefix(prefixes[0]) in out for line in key)
    assert out.startswith("before\n")
    assert out.endswith("\nafter")
    assert _compaction(text).action == "refused"
    assert incident_synthesizer._redact(text) is None


@pytest.mark.parametrize("fields", [_FIELD_LINES, ()], ids=["encrypted", "first line lost"])
@pytest.mark.parametrize("outer", ["", "RSA "])
def test_a_header_of_another_key_without_a_footer_refuses_the_input(outer: str, fields: tuple[str, ...]) -> None:
    """The log lost what tells that the lines below the block are the rest of a key."""
    rng = random.Random(_SEED)
    key = _body(rng, "EC ", lines=5)
    start = "MC4CAQAwBQYDK2VwBCIEI" if not outer else "MIIEpAIBAAKCAQEA"
    block = [_header(outer), start + _rand(rng, _B64, 43), _header("EC "), *fields, _LOG_LINE, *key[1:3]]
    text = "\n".join([*block, _header(outer, "END"), *key[3:]])
    assert _compaction(text).action == "refused"


@pytest.mark.parametrize("outer", ["", "RSA ", "EC "])
def test_a_message_in_a_key_that_names_its_own_header_leaves_one_hit(outer: str) -> None:
    rng = random.Random(_SEED)
    start = "MC4CAQAwBQYDK2VwBCIEI" if not outer else "MIIEpAIBAAKCAQEA"
    lines = [start + _rand(rng, _B64, 43), f"saw {_header(outer)}", _rand(rng, _B64, 64)]
    decision = _compaction("\n".join([_header(outer), *lines, _header(outer, "END")]))
    assert (decision.action, len(decision.findings)) == ("redacted", 1)


@pytest.mark.parametrize("space", ["\n", "\r\n", "\r", "\v", "\f", "\x85", "\u2028", "\u2029"])
def test_the_merge_gate_finds_a_header_with_a_line_end_in_it(space: str) -> None:
    header = _header().replace("BEGIN ", f"BEGIN{space}")
    text = f"one\ntwo {header}\nMC4CAQAwBQYDK2VwBCIEI\nlast"
    assert [(hit.rule, hit.line_number, hit.block_merge) for hit in pii_output_gate.scan_text(text)] == [
        ("private_key", 2, True)
    ]
    diff = "@@ -1 +1,4 @@\n" + "\n".join(f"+{line}" for line in text.split("\n"))
    assert [(hit.rule, hit.line_number, hit.block_merge) for hit in pii_output_gate.scan_diff(diff)] == [
        ("private_key", 3, True)
    ]


@pytest.mark.parametrize("behind", ["x" * 20, "-" + "x" * 20, "_" + "X" * 30, "-sk-" + "ant-api03-" + "x" * 30])
def test_a_masking_run_behind_a_key_does_not_make_it_a_placeholder(behind: str) -> None:
    key = _openai_key(58, random.Random(_SEED))
    for hits in (pii_output_gate.scan_text(f"k {key}{behind} e"), pii_output_gate.scan_diff(f"+k {key}{behind} e")):
        assert [(hit.rule, hit.block_merge) for hit in hits] == [("openai_project_key", True)]
    masked = f"{key[:8]}{'x' * 58}{key[66:74]}{'x' * 58}"
    assert pii_output_gate.scan_text(f"k {masked} e") == []


@pytest.mark.parametrize("space", ["\r", "\f", "\u2028"])
def test_the_merge_gate_reports_each_of_two_keys_on_one_added_line(space: str) -> None:
    first, second = (f"+k {'AK' + 'IA'}{letter * 16}" for letter in "AB")
    hits = pii_output_gate.scan_diff(f"{first}{space}{second[1:]}")
    assert [(hit.rule, hit.line_number) for hit in hits] == [("aws_access_key", 1)] * 2


def test_the_merge_gate_reads_an_added_line_to_its_line_feed() -> None:
    key = _FAMILIES["anthropic"](random.Random(_SEED))
    for space in ("\r", "\f", "\u2028"):
        assert [hit.line_number for hit in pii_output_gate.scan_diff(f" old\n+progress{space}{key}\n")] == [2]


def test_many_allowed_hits_do_not_take_quadratic_time() -> None:
    config = sensitive_gate.GateConfig(
        extra_deny=("KEEP", "HIDE", r"(?s)<<.*>>"), allow=(f"extra.{hashlib.sha256(b'KEEP').hexdigest()[:8]}",)
    )
    text = "<<" + "KEEP HIDE\n" * 16_000 + ">>"
    begin = time.perf_counter()
    decision = sensitive_gate.scan_for_sensitive_content(text, config=config)
    assert time.perf_counter() - begin < 10  # below 1 s, and about 40 s when each hit reads all the allowed ones
    assert decision.action == "redacted"
    assert "HIDE" not in decision.text


@pytest.mark.parametrize("label", ["", "RSA "])
def test_many_whole_blocks_do_not_take_quadratic_time(label: str) -> None:
    rng = random.Random(_SEED)
    start = "MC4CAQAwBQYDK2VwBCIEI" if not label else "MIIEpAIBAAKCAQEA"
    block = "\n".join([_header(label), start + _rand(rng, _B64, 43), _header(label, "END"), ""])
    begin = time.perf_counter()
    assert len(_compaction(block * 32_000).findings) == 32_000
    assert time.perf_counter() - begin < 20  # about 3 s, and about 50 s when each block reads all the others


_MANY_BLOCKS: dict[str, Callable[[int], list[str]]] = {
    "in one another": lambda n: [_header(), _LONG_START] * n + [_header(edge="END")] * n,
    "headers named in one": lambda n: [
        *(_header(), *_body(random.Random(_SEED)), *[f"saw {_header()}"] * n, *_body(random.Random(1))),
        *[_header(edge="END")] * 2,
    ],
    "overlapping": lambda n: [
        *(line for i in range(n) for line in (_header(f"L{i} "), _LONG_START)),
        *(_header(f"L{i} ", "END") for i in range(n)),
    ],
    "overlapping, with one inside each": lambda n: [
        *(line for i in range(n) for line in (_header(f"L{i} "), _LONG_START, _header("EC "), _LONG_START)),
        *(_header(f"L{i} ", "END") for i in range(n)),
    ],
}


@pytest.mark.parametrize("allow", [(), ("content.pem-private-key",)], ids=["", "allowed"])
@pytest.mark.parametrize("shape", list(_MANY_BLOCKS))
def test_the_compaction_gate_does_not_hash_each_of_many_blocks_in_one_another(
    shape: str, allow: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    hashed: list[int] = []
    real = sensitive_gate._span_hash

    def counted(text: str, start: int, end: int) -> str:
        hashed.append(end - start)
        return real(text, start, end)

    monkeypatch.setattr(sensitive_gate, "_span_hash", counted)
    text = "\n".join(_MANY_BLOCKS[shape](500))
    decision = sensitive_gate.scan_for_sensitive_content(text, config=sensitive_gate.GateConfig(allow=allow))
    assert sum(hashed) < 60 * len(text)  # and more than 200 times the text when each block is hashed
    assert decision.action == "refused" or _LONG_START not in decision.text or allow


@pytest.mark.parametrize("shape", list(_MANY_BLOCKS))
def test_the_merge_gate_marks_each_character_of_many_blocks_once(shape: str, monkeypatch: pytest.MonkeyPatch) -> None:
    written: list[int] = []

    class Counted(bytearray):
        def __setitem__(self, key: Any, value: Any) -> None:
            written.append(len(value))
            super().__setitem__(key, value)

    text = "\n".join(_MANY_BLOCKS[shape](500))
    marked = bytearray(len(text))
    for block in private_keys(text):
        for start, end in block.spans:
            marked[start:end] = b"\x01" * (end - start)
    monkeypatch.setattr(pii_output_gate, "bytearray", Counted, raising=False)
    assert pii_output_gate._private_key_mask(text) == marked
    # Written whole, the blocks take about 250 times the text, and 1.8 times for "headers named in one".
    assert 0 < sum(written) <= len(text)


def test_an_allowed_block_does_not_let_the_next_ones_in_it_pass() -> None:
    """With an entry for the outer key, and then with one for the first key in it as well."""
    rng = random.Random(_SEED)
    keys = [[_header(label), *_body(rng, label)] for label in ("", "RSA ", "EC ")]
    text = "\n".join(
        [*(line for key in keys for line in key), *(_header(label, "END") for label in ("EC ", "RSA ", ""))]
    )
    allow: tuple[str, ...] = ()
    for passed in range(3):
        decision = sensitive_gate.scan_for_sensitive_content(text, config=sensitive_gate.GateConfig(allow=allow))
        (hit,) = decision.findings
        assert (hit.start, hit.end) == (text.index(keys[passed][0]), len(text))
        assert all(line not in decision.text for key in keys[passed:] for line in key)
        allow += (f"{hit.rule_id}:{hit.span_hash[:8]}",)
    assert (
        sensitive_gate.scan_for_sensitive_content(text, config=sensitive_gate.GateConfig(allow=allow)).action == "allow"
    )


def test_a_long_row_of_overlapping_keys_is_removed_whole() -> None:
    rng = random.Random(_SEED)
    count = sensitive_gate._MOST_OVERLAPS + 5
    keys = [[_header(f"L{i} "), *_body(rng)] for i in range(count)]
    lines = [*(line for key in keys for line in key), *(_header(f"L{i} ", "END") for i in range(count))]
    decision = _compaction("\n".join(["before", *lines, "after"]))
    assert len(decision.findings) == sensitive_gate._MOST_OVERLAPS
    assert not any(line in decision.text for line in lines)
    assert decision.text.startswith("before\n")
    assert decision.text.endswith("\nafter")


def test_many_labels_with_a_second_footer_do_not_take_quadratic_time() -> None:
    """Between the two footers of each there is no more of a key, so each looks through all of it."""
    rng = random.Random(_SEED)
    keys = [line for i in range(500) for line in (_header(f"L{i} "), *_body(rng))]
    footers = [_header(f"L{i} ", "END") for i in range(500)]
    text = "\n".join([*keys, *footers, *["a1 b2 c3 worker finished the step"] * 30_000, *footers])
    begin = time.process_time()
    assert len(list(private_keys(text))) == 500
    assert time.process_time() - begin < 10  # 0.5 s, and more than 100 s when each footer reads it again


@pytest.mark.parametrize("far", [0, 200])
def test_a_key_goes_on_to_its_footer_past_the_marker_of_another_one(far: int) -> None:
    """A message names the footer of the key, and below the rest of it one names another header."""
    key = _body(random.Random(_SEED), "RSA ", lines=5)
    other = [f"saw {_header('EC ')}", *["worker finished the step"] * far]
    lines = [_header("RSA "), *key[:3], f"saw {_header('RSA ', 'END')}", *key[3:], *other, _header("RSA ", "END")]
    text = "\n".join(["before", *lines, "after"])
    assert not any(line in post_tool_enforcement.redact_tool_output(text) for line in key)
    (found, _) = private_keys(text)
    assert (found.whole, found.spans) == (True, [(len("before\n"), len(text) - len("\nafter"))])


def _nested(outer: str) -> tuple[str, str]:
    """Return a key of the kind *outer* and the key of the other kind that is inside it."""
    rng = random.Random(_SEED)
    if outer == "anthropic":
        inner = "sk-" + "proj-" + _rand(rng, _URL, 20) + "T3Blb" + "kFJ" + _rand(rng, _URL, 20)
        return "sk-" + "ant-api03-x" + inner + _rand(rng, _URL, 92 - len(inner)) + "AA", inner
    inner = "sk-" + "ant-api03-" + _rand(rng, _URL, 51) + "T3Blb" + "kFJ" + _rand(rng, _URL, 34) + "AA"
    return "sk-" + "proj-" + _rand(rng, _URL, 10) + inner + _rand(rng, _URL, 38), inner


def _allow_first(text: str, *extra_deny: str) -> tuple[sensitive_gate.GateFinding, sensitive_gate.GateDecision]:
    """Return the first hit in *text*, and the decision with an allowlist entry for that one."""
    config = sensitive_gate.GateConfig(extra_deny=extra_deny)
    hit = sensitive_gate.scan_for_sensitive_content(text, config=config).findings[0]
    config = sensitive_gate.GateConfig(extra_deny=extra_deny, allow=(f"{hit.rule_id}:{hit.span_hash[:8]}",))
    return hit, sensitive_gate.scan_for_sensitive_content(text, config=config)


@pytest.mark.parametrize("reported_as", ["content.entropy-assignment", "extra."])
def test_an_entry_for_a_key_that_another_rule_reports_does_not_let_the_other_kind_pass(reported_as: str) -> None:
    around, inner = _nested("openai-project")
    if reported_as == "extra.":
        hit, decision = _allow_first(f"note {around} end", re.escape(around))
    else:
        hit, decision = _allow_first(f"DEPLOY_TOKEN={around}")
    assert hit.rule_id.startswith(reported_as)
    assert decision.action == "redacted"
    assert inner not in decision.text


@pytest.mark.parametrize("outer", ["anthropic", "openai-project"])
def test_an_extra_rule_for_a_key_does_not_let_it_pass_inside_an_allowed_one(outer: str) -> None:
    around, inner = _nested(outer)
    hit, decision = _allow_first(f"note {around} end", re.escape(inner))
    assert hit.rule_id == f"content.{outer}-key"
    assert decision.action == "redacted"
    assert inner not in decision.text


def test_an_extra_rule_for_a_block_does_not_let_a_key_inside_it_pass() -> None:
    rng = random.Random(_SEED)
    lines = [_header("RSA "), *_body(rng, "RSA ", 4), _header("RSA ", "END")]
    inner = _FAMILIES["anthropic"](rng)
    # With its footer named inside, only the shared rule finds the whole block.
    block = "\n".join([*lines[:2], f"waiting for {_header('RSA ', 'END')} of {inner}", *lines[2:]])
    hit, decision = _allow_first(f"found\n{block}", re.escape(block))
    assert hit.rule_id.startswith("extra.")
    assert decision.action == "redacted"
    assert inner not in decision.text
    assert lines[2] in decision.text


@pytest.mark.parametrize("plus", ["+", "\\u002b"])
def test_escapes_above_a_block_do_not_change_what_an_entry_lets_pass(plus: str) -> None:
    """A header named inside the block has its first key below the footer of the block."""
    rng = random.Random(_SEED)
    lines = [_header("EC "), *_body(rng, "EC ", 4), _header("EC ", "END")]
    block = "\n".join([*lines[:-1], f"expected {_header('RSA ')}", lines[-1]])
    below = _body(rng, "RSA ")
    text = "\n".join([plus * 30, block, *below])
    named = next(key for key in private_keys(text) if key.label == "RSA")
    assert text[named.first_below :].startswith(below[0])
    allow = f"content.pem-private-key:{hashlib.sha256(block.encode()).hexdigest()[:8]}"
    decision = sensitive_gate.scan_for_sensitive_content(text, config=sensitive_gate.GateConfig(allow=(allow,)))
    assert [hit.rule_id for hit in decision.suppressed] == ["content.pem-private-key"]
    assert block in decision.text


@pytest.mark.parametrize("outer", ["anthropic", "openai-project"])
def test_an_allowed_provider_key_does_not_let_the_other_kind_pass(outer: str) -> None:
    around, inner = _nested(outer)
    config = sensitive_gate.GateConfig(allow=(f"content.{outer}-key",))
    decision = sensitive_gate.scan_for_sensitive_content(f"note {around} end", config=config)
    assert [hit.rule_id for hit in decision.suppressed] == [f"content.{outer}-key"]
    assert decision.action == "redacted"
    assert inner not in decision.text


@pytest.mark.parametrize("joint", ["", "_", "-old-"])
@pytest.mark.parametrize("families", list(itertools.permutations(("anthropic", "openai_project"))))
def test_an_allowed_provider_key_does_not_let_one_directly_behind_it_pass(
    families: tuple[str, str], joint: str
) -> None:
    rng = random.Random(_SEED)
    first, second = (_FAMILIES[family](rng) for family in families)
    kinds = [f"content.{family.replace('_', '-')}-key" for family in families]
    for allowed, other, hidden in ((kinds[0], kinds[1], second), (kinds[1], kinds[0], first)):
        config = sensitive_gate.GateConfig(allow=(allowed,))
        decision = sensitive_gate.scan_for_sensitive_content(f"note {first}{joint}{second} end", config=config)
        assert decision.action == "redacted"
        assert other in {hit.rule_id for hit in decision.findings}
        assert _removed(hidden, decision.text)


@pytest.mark.parametrize("kind", ["aws-access-key", "github-token"])
def test_an_allowed_openai_key_does_not_let_a_secret_directly_behind_it_pass(kind: str) -> None:
    rng = random.Random(_SEED)
    secrets = {
        "aws-access-key": "AK" + "IA" + _rand(rng, string.ascii_uppercase + string.digits, 16),
        "github-token": "gh" + "p_" + _rand(rng, string.ascii_letters + string.digits, 36),
    }
    key, secret = _openai_key(58, rng), secrets[kind]
    config = sensitive_gate.GateConfig(allow=("content.openai-project-key",))
    decision = sensitive_gate.scan_for_sensitive_content(f"note {key}-{secret} end", config=config)
    assert (decision.action, [hit.rule_id for hit in decision.findings]) == ("redacted", [f"content.{kind}"])
    assert decision.text.startswith(f"note {key}-[REDACTED:content.{kind}:")
    assert decision.text.endswith("] end")
    # Without the entry it is hidden with the key.
    assert _compaction(f"note {key}-{secret} end").text.endswith("] end")
    assert secret[4:] not in _compaction(f"note {key}-{secret} end").text


def test_an_allowed_hit_covers_nothing_above_it() -> None:
    text = "foo " + "AK" + "IA" + _rand(random.Random(_SEED), string.ascii_uppercase, 16)
    config = sensitive_gate.GateConfig(extra_deny=("(?=foo)",), allow=("content.aws-access-key",))
    decision = sensitive_gate.scan_for_sensitive_content(text, config=config)
    assert decision.action == "redacted"
    assert [hit.rule_id.split(".")[0] for hit in decision.findings] == ["extra"]


def _overlapping(rng: random.Random, first: str) -> tuple[str, str]:
    """Return two keys, the second one starting inside the first, and the first."""
    if first == "openai_project":
        head = "sk-" + "proj-" + _rand(rng, _URL, 74) + "T3Blb" + "kFJ" + _rand(rng, _URL, 8)
        return head + _FAMILIES["anthropic"](rng), head
    if first == "openai_twice":
        head = "sk-" + "proj-" + _rand(rng, _URL, 20) + "T3Blb" + "kFJ" + _rand(rng, _URL, 4)
        return head + "sk-" + "proj-" + _rand(rng, _URL, 20) + "T3Blb" + "kFJ" + _rand(rng, _URL, 20), head
    prefix = "sk-" + "ant-api03-"
    start = prefix + _rand(rng, string.ascii_letters, 40)
    body = start[len(prefix) :] + prefix + _rand(rng, string.ascii_letters, 40)
    head = prefix + body
    return head + _rand(rng, string.ascii_letters, 93 - len(body)) + "AA" + _rand(
        rng, string.ascii_letters, 51
    ) + "AA", head


@pytest.mark.parametrize("first", ["openai_project", "openai_twice", "anthropic"])
def test_keys_that_overlap_are_removed_whole(first: str) -> None:
    text, head = _overlapping(random.Random(_SEED), first)
    logged = f"the worker printed {text} before it failed"
    assert incident_synthesizer._redact(logged) == "the worker printed *** before it failed"
    assert post_tool_enforcement.redact_tool_output(logged) == "the worker printed [REDACTED] before it failed"
    decision = _compaction(logged)
    assert _removed(text, decision.text) and head[:20] not in decision.text
    findings = pii_output_gate.scan_text(logged)
    # Each of the two is a finding: with one of them exempt, the other one still counts.
    both = {"openai_project": ["anthropic", "openai_project"], "openai_twice": ["openai_project"] * 2}
    assert [finding.rule for finding in findings] == [f"{kind}_key" for kind in both.get(first, ["anthropic"] * 2)]
    assert all(finding.block_merge and "***" in finding.redacted_match for finding in findings)
    report = pii_output_gate.format_findings(findings)
    assert not any(text[i : i + 8] in report for i in range(13, len(text) - 7))


@pytest.mark.parametrize("kind", ["anthropic", "openai_project"])
def test_a_key_that_starts_inside_a_placeholder_is_reported(kind: str) -> None:
    rng = random.Random(_SEED)
    if kind == "anthropic":
        prefix, half = "sk-" + "ant-api03-", _rand(rng, string.ascii_letters, 40)
        real = prefix + half + "AA" + _rand(rng, string.ascii_letters, 51) + "AA"
        text = prefix + "x" * 20 + _rand(rng, string.ascii_letters, 20) + real
    else:
        middle = "T3Blb" + "kFJ"
        real = "sk-" + "proj-" + _rand(rng, string.ascii_letters, 20) + middle + _rand(rng, string.ascii_letters, 20)
        text = "sk-" + "proj-" + "x" * 20 + middle + _rand(rng, string.ascii_letters, 4) + real
    assert len(list(credential_patterns.key_matches(text))) == 2
    (finding,) = pii_output_gate.scan_text(f"log {text} end")
    assert (finding.rule, finding.block_merge) == (f"{kind}_key", True)
    assert [hit.rule for hit in pii_output_gate.scan_diff(f"+log {text} end")] == [finding.rule]
    assert incident_synthesizer._redact(f"log {text} end") == "log *** end"


@pytest.mark.parametrize("kind", ["anthropic", "openai_project"])
def test_merge_gate_excerpt_hides_the_line_of_a_private_key(kind: str) -> None:
    rng = random.Random(_SEED)
    lines = [_header("RSA "), *_body(rng, "RSA ", 4), _header("RSA ", "END")]
    mixed = "\n".join([*lines[:2], f"{lines[2]} {_FAMILIES[kind](rng)} {lines[3]}", *lines[4:]])
    in_diff = "--- a/log\n+++ b/log\n" + "\n".join(f"+{line}" for line in mixed.split("\n"))
    for findings in (pii_output_gate.scan_text(mixed), pii_output_gate.scan_diff(in_diff)):
        assert [finding.rule for finding in findings] == ["private_key", f"{kind}_key"]
        report = pii_output_gate.format_findings(findings)
        assert not any(line[-4:] in report or line[:4] in report for line in lines[1:4])


@pytest.mark.parametrize("kind", ["anthropic", "openai_project"])
def test_incident_with_a_key_inside_a_private_key_is_kept(kind: str) -> None:
    rng = random.Random(_SEED)
    lines = [_header("RSA "), *_body(rng, "RSA ", 4), _header("RSA ", "END")]
    text = "\n".join(["before", *lines[:2], f"saw {_FAMILIES[kind](rng)}", *lines[2:], "after"])
    assert incident_synthesizer._redact(text) == "before\n***\nafter"


@pytest.mark.parametrize("message", ["parser expects {}", "{} is missing", "INFO saw {}, then {}"])
@pytest.mark.parametrize("label", ["", "RSA ", "EC ", "OPENSSH ", "ENCRYPTED "])
def test_incident_with_a_footer_named_inside_a_key_leaves_none_of_it(label: str, message: str) -> None:
    rng = random.Random(_SEED)
    footer = _header(label, "END")
    body = _body(rng, label, 4)
    for at in range(1, 4):
        lines = [_header(label), *body[:at], message.format(footer, footer), *body[at:], footer]
        assert incident_synthesizer._redact("\n".join(["before", *lines, "after"])) == "before\n***\nafter"


def test_incident_with_a_short_key_around_a_named_footer_leaves_none_of_it() -> None:
    der = ed25519.Ed25519PrivateKey.generate().private_bytes(Encoding.DER, PrivateFormat.PKCS8, NoEncryption())
    data = base64.b64encode(der).decode()
    footer = _header("", "END")
    text = "\n".join([_header(), data[:32], f"parser expects {footer}", data[32:], footer])
    assert incident_synthesizer._redact(f"before\n{text}\nafter") == "before\n***\nafter"


def test_merge_gate_holds_a_real_key_with_four_x_in_it() -> None:
    rng = random.Random(_SEED)
    key = "sk-" + "ant-api03-xXxX" + _rand(rng, _URL, 89) + "AA"
    assert [finding.rule for finding in pii_output_gate.scan_text(key)] == ["anthropic_key"]
    assert incident_synthesizer._redact(f"log {key} end") == "log *** end"
    placeholder = "sk-" + "ant-api03-" + "x" * 93 + "AA"
    assert pii_output_gate.scan_text(f"ANTHROPIC_API_KEY={placeholder}") == []


def test_merge_gate_excerpt_hides_an_exempt_match_next_to_a_key() -> None:
    rng = random.Random(_SEED)
    exempt = "gh" + "p_xxxx" + _rand(rng, string.ascii_letters, 36)
    findings = pii_output_gate.scan_text(f"{exempt}, {_FAMILIES['anthropic'](rng)}")
    assert [finding.rule for finding in findings] == ["anthropic_key"]
    assert exempt[-8:] not in findings[0].redacted_match


#: What ends a line, real or as an encoder of JSON writes it.
_LINE_ENDS = {
    "carriage return": "\r",
    "two returns and a line feed": "\r\r\n",
    "vertical tab": "\v",
    "form feed": "\f",
    "record separator": "\x1e",
    "next line": "\x85",
    "line separator": "\u2028",
    "paragraph separator": "\u2029",
    "written line separator": "\\u2028",
    "written line feed": "\\u000a",
    "written return and line feed": "\\u000D\\u000A",
}


@pytest.mark.parametrize("end", _LINE_ENDS)
@pytest.mark.parametrize("prefix", ["", "worker 1 | "])
@pytest.mark.parametrize("footer", [False, True])
def test_a_key_with_other_line_ends_leaves_no_line(end: str, prefix: str, footer: bool) -> None:
    der = ed25519.Ed25519PrivateKey.generate().private_bytes(Encoding.DER, PrivateFormat.PKCS8, NoEncryption())
    for lines in (textwrap.wrap(base64.b64encode(der).decode(), 16), _body(random.Random(_SEED), "RSA ")):
        label = "" if len(lines[0]) == 16 else "RSA "
        text = [_header(label), *lines, *([_header(label, "END")] if footer else [])]
        out = post_tool_enforcement.redact_tool_output(
            _LINE_ENDS[end].join(["one", *(prefix + line for line in text), "two words"])
        )
        assert not any(line in out for line in lines)
        assert out.startswith("one") and out.endswith("two words")


@pytest.mark.parametrize("end", ["\r", "\r\r\n", "\u2028"])
@pytest.mark.parametrize("last", ["", "\n", "x"])
def test_a_long_run_of_line_ends_does_not_take_quadratic_time(end: str, last: str) -> None:
    text = f"{_header()}{end * 100_000}{last}"
    begin = time.perf_counter()
    list(private_keys(text))
    assert time.perf_counter() - begin < 3


def test_many_labels_with_encryption_fields_do_not_take_quadratic_time() -> None:
    field = f"DEK-Info: AES-128-CBC,{'0A' * 16}"
    text = "".join(f"{_header(f'L{index} ')}\n{field}\n" for index in range(16_000))
    begin = time.perf_counter()
    assert len(list(private_keys(text))) == 16_000
    assert time.perf_counter() - begin < 5


#: Two keys printed at the same time with one footer between them: H and F are the header
#: and the footer, ``a`` the lines of the one key and ``b`` those of the other.
_ONE_FOOTER = {
    "both headers first": "H H a0 a1 F b0 b1",
    "header between the lines": "H a0 H a1 F b0 b1",
    "a line before the footer": "H H b0 a0 a1 F b1 b2",
    "short block, header last": "H a0 H F b0",
    "short block, headers first": "H H a0 F b0",
}


@pytest.mark.parametrize("label", ["", "RSA "])
@pytest.mark.parametrize("between", [[], ["retrying now"]])
@pytest.mark.parametrize("prefix", ["", "app | "])
@pytest.mark.parametrize("order", _ONE_FOOTER.values(), ids=list(_ONE_FOOTER))
def test_a_header_without_a_footer_of_its_own_is_of_another_key(
    order: str, prefix: str, between: list[str], label: str
) -> None:
    rng = random.Random(_SEED)
    first, second = _body(rng, label, 2), _body(rng, label, 3)
    lines = {"H": _header(label), "F": _header(label, "END")}
    lines |= {f"a{index}": line for index, line in enumerate(first)}
    lines |= {f"b{index}": line for index, line in enumerate(second)}
    printed = [lines[name] for name in order.split()]
    end = printed.index(_header(label, "END")) + 1
    printed[end:end] = between
    text = "\n".join(prefix + line for line in printed)
    assert _compaction(text).action == "refused"
    assert incident_synthesizer._redact(text) is None
    if not between:
        out = post_tool_enforcement.redact_tool_output(text)
        assert not any(line in out for line in second)


@pytest.mark.parametrize("label", ["", "RSA "])
def test_a_header_named_in_a_sentence_in_a_key_is_of_no_other_key(label: str) -> None:
    body = _body(random.Random(_SEED), label, 4)
    said = f"expected {_header(label)} here"
    text = "\n".join([_header(label), *body[:2], said, *body[2:], _header(label, "END")])
    assert post_tool_enforcement.redact_tool_output(text) == "[REDACTED]"
    assert _compaction(text).action == "redacted"
    assert incident_synthesizer._redact(text) == "***"


_PGP_HEADER = f"{_DASHES}BEGIN PGP PRIVATE KEY BLOCK{_DASHES}"


@pytest.mark.parametrize("label", ["", "RSA ", "EC "])
def test_a_header_of_two_words_without_a_footer_refuses_inside_a_block(label: str) -> None:
    rng = random.Random(_SEED)
    body, other = _body(rng, label, 3), [_rand(rng, _B64, 64) for _ in range(12)]
    text = "\n".join([_header(label), body[0], _PGP_HEADER, *body[1:], _header(label, "END"), *other])
    assert _compaction(text).action == "refused"


def test_a_whole_pgp_key_is_redacted() -> None:
    rng = random.Random(_SEED)
    footer = _PGP_HEADER.replace("BEGIN", "END")
    text = "\n".join([_PGP_HEADER, *(_rand(rng, _B64, 64) for _ in range(3)), footer])
    assert _compaction(text).action == "redacted"


def test_a_token_next_to_a_removed_key_is_masked() -> None:
    """The scanner knows a longer token only, and reports nothing once the key is out."""
    token = ".".join(["ey" + "JhbGciOiJIUzI1NiJ9", "eyJzdWIiOiJ1LTE4NDIifQ", "c2lnbmF0dXJl" * 3])
    text = f"Request failed. Authorization used {token}\n{_pem(random.Random(_SEED))}"
    assert incident_synthesizer._redact(text) == "Request failed. Authorization used ***\n***"


def test_a_header_that_lost_its_footer_to_a_removed_key_drops_the_case() -> None:
    """The scanner knows no label of two words, and the footer below was that of the whole key."""
    rng = random.Random(_SEED)
    lines = [_rand(rng, _B64, 64) for _ in range(12)]
    text = "\n".join([_header("OPENSSH ENCRYPTED "), *lines, _pem(rng)])
    assert incident_synthesizer._redact(text) is None


def test_a_long_run_of_backslashes_behind_a_header_does_not_take_quadratic_time() -> None:
    text = f"the file starts with {_header()} and then " + "\\" * 50_000
    begin = time.perf_counter()
    list(private_keys(text))
    assert time.perf_counter() - begin < 3  # about 10 s when the run is read from each backslash


def test_a_start_rejected_above_a_footer_is_read_again_above_an_earlier_marker() -> None:
    """The header in the middle ends the line above it, so that the line is one of the RSA key."""
    line = _BODY_START[""][:12]
    text = f"{_header('RSA ')}\n{line}\n{line}\\n{_header()}\n{line}{_header('RSA ', 'END')}"
    key = next(iter(private_keys(text)))
    assert key.found
    assert [text[start:end] for start, end in key.spans] == [_header("RSA "), line]


def test_blocks_in_one_another_with_a_header_beside_each_do_not_take_quadratic_time() -> None:
    lines = [_header(), _header("RSA ")] * 1_000 + [_BODY_START[""][:12]] * 2_000 + [_header("RSA ", "END")] * 1_000
    begin = time.perf_counter()
    list(private_keys("\n".join(lines)))
    assert time.perf_counter() - begin < 3  # about 10 s when each block reads all the starts again
