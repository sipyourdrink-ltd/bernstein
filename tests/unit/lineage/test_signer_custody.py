"""Lineage JWS signing through a non-exportable custody signer."""

from __future__ import annotations

from pathlib import Path
from typing import Literal
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from bernstein.core.lineage.identity import AgentCard, DetachedJwsSigner, verify_detached
from bernstein.core.persistence.lineage_signer import LineageSignerError
from bernstein.core.security.key_custody import FileBasedKMSAdapter, public_key_jwk_for


class _CustodySigner:
    """Expose signing and the public key, with no private-key export API."""

    def __init__(self) -> None:
        self._key = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
        self.calls: list[bytes] = []

    def sign(self, payload: bytes) -> bytes:
        self.calls.append(payload)
        return self._key.sign(payload)

    def public_key_jwk(self) -> dict[str, str]:
        return public_key_jwk_for(self._key.public_key())

    def public_pem(self) -> str:
        return (
            self._key.public_key()
            .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
            .decode("ascii")
        )


def test_custody_signer_never_parses_private_pem_and_produces_valid_lineage_jws() -> None:
    custody = _CustodySigner()
    card = AgentCard("agent:fixture", "fixture-key", custody.public_pem())
    with patch.object(serialization, "load_pem_private_key", side_effect=AssertionError("private PEM parsed")):
        signer = DetachedJwsSigner.from_signer(custody, kid=card.kid)
        signed = signer.sign(b"canonical lineage bytes")

    assert verify_detached(b"canonical lineage bytes", signed, card)
    assert not verify_detached(b"different bytes", signed, card)
    assert len(custody.calls) == 1
    protected, _, _signature = signed.split(".")
    assert custody.calls == [protected.encode("ascii") + b".canonical lineage bytes"]
    assert "_CustodySigner" not in repr(signer)


def test_custody_and_legacy_pem_emit_byte_identical_signatures() -> None:
    custody = _CustodySigner()
    key = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    legacy = DetachedJwsSigner.from_pem(pem, kid="fixture-key")
    opaque = DetachedJwsSigner.from_signer(custody, kid="fixture-key")

    assert opaque.sign(b"canonical payload") == legacy.sign(b"canonical payload")


def test_real_file_custody_adapter_signs_with_existing_verifier(tmp_path: Path) -> None:
    fixture_key = tmp_path / "fixture-key.raw"
    fixture_key.write_bytes(bytes(range(32)))
    adapter = FileBasedKMSAdapter(fixture_key)
    signer = DetachedJwsSigner.from_signer(adapter, kid="fixture-key")
    card = AgentCard("agent:fixture", "fixture-key", _CustodySigner().public_pem())

    assert verify_detached(b"payload", signer.sign(b"payload"), card)


@pytest.mark.parametrize("key_format", ["pem", "raw32"])
def test_explicit_file_format_signs_and_advertises_after_one_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key_format: Literal["pem", "raw32"]
) -> None:
    path = tmp_path / "fixture.key"
    key = Ed25519PrivateKey.generate()
    if key_format == "pem":
        path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )
    else:
        path.write_bytes(key.private_bytes_raw())
    read_bytes = Path.read_bytes
    reads: list[Path] = []

    def count_read(source: Path) -> bytes:
        reads.append(source)
        return read_bytes(source)

    monkeypatch.setattr(Path, "read_bytes", count_read)
    adapter = FileBasedKMSAdapter(path, kid="fixture", key_format=key_format)
    assert adapter.sign(b"message") == key.sign(b"message")
    assert adapter.public_key_jwk() == public_key_jwk_for(key.public_key(), kid="fixture")
    assert reads == [path]


def test_default_auto_keeps_padded_raw_compatibility(tmp_path: Path) -> None:
    path = tmp_path / "fixture.key"
    seed = b"q" * 32
    path.write_bytes(seed + b"\n")
    assert FileBasedKMSAdapter(path).sign(b"message") == Ed25519PrivateKey.from_private_bytes(seed).sign(b"message")
    with pytest.raises(LineageSignerError, match="32 bytes"):
        FileBasedKMSAdapter(path, key_format="raw32")


def test_explicit_pem_requires_ed25519_and_missing_path_is_preserved(tmp_path: Path) -> None:
    path = tmp_path / "fixture.pem"
    with pytest.raises(LineageSignerError, match="not found") as missing:
        FileBasedKMSAdapter(path, key_format="pem")
    assert isinstance(missing.value.__cause__, FileNotFoundError)
    assert not path.exists()
    other_key = ec.generate_private_key(ec.SECP256R1())
    path.write_bytes(
        other_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    with pytest.raises(LineageSignerError, match="not Ed25519"):
        FileBasedKMSAdapter(path, key_format="pem")


def test_custody_refusal_propagates_without_signing_a_fallback() -> None:
    class RefusingSigner:
        def sign(self, payload: bytes) -> bytes:
            raise RuntimeError("custody refused")

    signer = DetachedJwsSigner.from_signer(RefusingSigner(), kid="fixture-key")
    with pytest.raises(RuntimeError, match="custody refused"):
        signer.sign(b"payload")
