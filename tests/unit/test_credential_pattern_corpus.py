"""Recall and wrong holds of the secret checks on a seeded synthetic corpus.

Covers Anthropic (``sk-ant-``) and OpenAI project (``sk-proj-``) keys and PEM
private keys on the four checks that share ``credential_patterns``. Every fake
key is assembled at run time, so no key-shaped string is stored in this file.
"""

from __future__ import annotations

import json
import random
import re
import string
from typing import TYPE_CHECKING

import pytest
from cryptography.hazmat.primitives.asymmetric import ec, ed448, ed25519, rsa, x25519
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

from bernstein.core.security import guardrails, pii_output_gate, post_tool_enforcement
from bernstein.core.security.credential_patterns import UNLABELLED_KEY_BLOCK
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
    "openai_project": lambda rng: "sk-" + "proj-" + _rand(rng, _URL, 74),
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
    """True when no line of the key material is left in *output*."""
    lines = secret.split("\n")
    material = lines[1:-1] if len(lines) > 1 else lines
    return not any(line in output for line in material)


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
    missed = []
    for index, wrap in enumerate(_CONTEXTS):
        for _ in range(_SAMPLES):
            secret = _FAMILIES[family](rng)
            text = wrap(secret)
            if not caught(text, secret):
                missed.append(index)
    total = len(_CONTEXTS) * _SAMPLES
    assert not missed, f"{check} {family}: recall {total - len(missed)}/{total}, missed contexts {sorted(set(missed))}"


@pytest.mark.parametrize("check", _CHECKS)
def test_wrong_holds_on_clean_messages_stay_within_limit(check: str) -> None:
    rng = random.Random(_SEED)
    holds, _ = _CHECKS[check]
    messages = [template(rng) for template in _CLEAN for _ in range(_CLEAN_PER_TEMPLATE)]
    rate = 10_000 * sum(holds(m) for m in messages) / len(messages)
    assert rate <= _MAX_HOLDS_PER_10K[check], f"{check}: {rate:.0f} wrong holds per 10k clean messages"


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
    assert out == "[REDACTED]\nexit status 0"


@pytest.mark.parametrize("label", _BODY_START)
def test_hook_redactor_removes_a_whole_key_from_prefixed_log_lines(label: str) -> None:
    pem = [_header(label), *_body(random.Random(_SEED), label), _header(label, "END")]
    out = post_tool_enforcement.redact_tool_output("\n".join(f"10:15:02 INFO {line}" for line in pem))
    assert out == "10:15:02 INFO [REDACTED]"


def test_hook_redactor_keeps_the_text_around_a_key() -> None:
    pem = _pem(random.Random(_SEED))
    out = post_tool_enforcement.redact_tool_output(f"before\n{pem}\nbetween\n{pem}\nafter")
    assert out == "before\n[REDACTED]\nbetween\n[REDACTED]\nafter"


@pytest.mark.parametrize("label", ["", "RSA "])
def test_hook_redactor_keeps_code_between_header_and_footer_constants(label: str) -> None:
    code = '"\n\ndef load(path):\n    return path.read_text()\n\nEND = "' + _header(label, "END") + '"\n'
    out = post_tool_enforcement.redact_tool_output(f'BEGIN = "{_header(label)}{code}')
    assert out == f'BEGIN = "[REDACTED]{code}'


@pytest.mark.parametrize(
    "layout",
    ["{h}\n{b}", "+{h}\n+{b}", "-{h}\n-{b}", "  1 | {h}\n  2 | {b}", "10:15:02 INFO {h}\n10:15:02 INFO {b}", "{h}{b}"],
)
@pytest.mark.parametrize("escaped", [False, True])
def test_compaction_gate_refuses_a_plain_header_key_without_a_footer(layout: str, escaped: bool) -> None:
    text = layout.format(h=_header(), b=_body(random.Random(_SEED))[0])
    assert _compaction(json.dumps(text) if escaped else text).action == "refused"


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


def test_plain_header_block_stops_at_the_next_header() -> None:
    """Without that stop, many headers and no footer would take quadratic time."""
    pem = _pem(random.Random(_SEED))
    cut_off = "\n".join(pem.split("\n")[:2])
    assert re.findall(UNLABELLED_KEY_BLOCK, f"{cut_off}\n{pem}") == [pem]


def test_compaction_gate_keeps_its_wider_anthropic_rule_and_span() -> None:
    decision = _compaction("sk-" + "ant-" + string.ascii_lowercase + "-")
    assert decision.action == "redacted"
    assert decision.text.endswith("]-")


@pytest.mark.parametrize("family", _FAMILIES)
def test_incident_redaction_masks_what_the_merge_gate_holds(family: str) -> None:
    """The synthesizer drops a case the gate still flags, so it must mask each format."""
    secret = _FAMILIES[family](random.Random(_SEED))
    redacted = incident_synthesizer._redact(f"the worker printed {secret} before it failed")
    assert redacted == "the worker printed *** before it failed"
