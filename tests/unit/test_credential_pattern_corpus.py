"""Recall and wrong holds of the secret checks on a seeded synthetic corpus.

Covers Anthropic (``sk-ant-``) and OpenAI project (``sk-proj-``) keys and PEM
private keys on the five checks that share ``credential_patterns``. Every fake
key is assembled at run time, so no key-shaped string is stored in this file.
"""

from __future__ import annotations

import json
import random
import string
from typing import TYPE_CHECKING

import pytest

from bernstein.core.security import guardrails, pii_output_gate, post_tool_enforcement
from bernstein.core.security.guardrail_pipeline import SecretLeakGuardrail
from bernstein.core.tokens import sensitive_gate
from bernstein.eval import incident_synthesizer

if TYPE_CHECKING:
    from collections.abc import Callable

_SEED = 20261222
_SAMPLES = 12
_CLEAN_PER_TEMPLATE = 25
_B64 = string.ascii_letters + string.digits + "+/"
_URL = string.ascii_letters + string.digits + "-_"
_DASHES = "-" * 5


def _rand(rng: random.Random, alphabet: str, length: int) -> str:
    return "".join(rng.choice(alphabet) for _ in range(length))


def _header(label: str = "", edge: str = "BEGIN") -> str:
    return f"{_DASHES}{edge} {label}PRIVATE KEY{_DASHES}"


def _pem(rng: random.Random, label: str = "") -> str:
    body = [_rand(rng, _B64, 64) for _ in range(rng.choice((1, 4, 25)))]
    return "\n".join([_header(label), *body, _header(label, "END")])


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
)

_HEX = "0123456789abcdef"

_CLEAN: tuple[Callable[[random.Random], str], ...] = (
    lambda rng: f"Fixed in commit {_rand(rng, _HEX, 40)}; see the trace.",
    lambda rng: f"request id {_rand(rng, _HEX, 8)}-{_rand(rng, _HEX, 4)}-{_rand(rng, _HEX, 12)} timed out",
    lambda rng: f"sha256:{_rand(rng, _HEX, 64)}",
    lambda rng: f"branch feat/task-ant-{_rand(rng, _HEX, 8)}-colony-optimisation-pass",
    lambda rng: f"slug desk-proj-{_rand(rng, _HEX, 8)}-floor-plan-for-the-office-move",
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
    "secret_leak_output": _detector(lambda t: not SecretLeakGuardrail().check_output(t, {}).passed),
    "hook_redactor": (
        lambda t: post_tool_enforcement.redact_tool_output(t) != t,
        lambda t, s: _removed(s, post_tool_enforcement.redact_tool_output(t)),
    ),
    "compaction_gate": (lambda t: _compaction(t).action != "allow", _compaction_stops),
}

#: Wrong holds per 10,000 clean messages. Four checks hold the template that
#: only names the plain PEM header (1 message in 12), as they did before the
#: patterns were shared; nothing else in the clean corpus may be held.
_MAX_HOLDS_PER_10K: dict[str, float] = {
    "merge_gate": 834,
    "janitor": 834,
    "secret_leak_output": 834,
    "hook_redactor": 834,
    "compaction_gate": 0,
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


@pytest.mark.parametrize("label", ["", "RSA ", "EC ", "OPENSSH ", "ENCRYPTED "])
@pytest.mark.parametrize("escaped", [False, True])
def test_hook_redactor_removes_a_key_cut_off_before_its_footer(label: str, escaped: bool) -> None:
    body = [_rand(random.Random(_SEED + i), _B64, 64) for i in range(3)]
    text = "\n".join([_header(label), *body])
    if escaped:
        text = json.dumps(text)
    out = post_tool_enforcement.redact_tool_output(text + "\nexit status 0")
    assert not any(line in out for line in body)
    assert "exit status 0" in out


def test_hook_redactor_keeps_the_text_around_a_key() -> None:
    pem = _pem(random.Random(_SEED))
    out = post_tool_enforcement.redact_tool_output(f"before\n{pem}\nbetween\n{pem}\nafter")
    assert out == "before\n[REDACTED]\nbetween\n[REDACTED]\nafter"


def test_compaction_gate_refuses_a_plain_header_key_without_a_footer() -> None:
    body = _rand(random.Random(_SEED), _B64, 64)
    assert _compaction(f"{_header()}\n{body}").action == "refused"
    assert _compaction(f"-{_header()}\n-{body}").action == "refused"


@pytest.mark.parametrize("family", _FAMILIES)
def test_incident_redaction_masks_what_the_merge_gate_holds(family: str) -> None:
    """The synthesizer drops a case the gate still flags, so it must mask each format."""
    secret = _FAMILIES[family](random.Random(_SEED))
    redacted = incident_synthesizer._redact(f"the worker printed {secret} before it failed")
    assert redacted == "the worker printed *** before it failed"
