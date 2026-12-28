"""Verify the producer's sidecar and the operator's detached seal independently."""

import base64
import hashlib
import json
import zipfile
from datetime import date

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from bernstein_verify.verify import verify_jws_detached, verify_pack


@pytest.fixture
def source_pack(tmp_path, monkeypatch):
    from bernstein.core.compliance.pack import build_article50_pack
    from bernstein.core.lineage.c2pa import (
        ManifestIdentity,
        manifest_to_dict,
        project_manifest,
        sign_manifest,
    )
    from bernstein.core.lineage.spine import LineageSpine
    from bernstein.core.security.audit import load_or_create_audit_key
    from bernstein.core.security.audit_dsse import export_public_key_pem, keyid_from_public_key

    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
    operator = Ed25519PrivateKey.generate()
    credential = Ed25519PrivateKey.generate()
    priv = tmp_path / "operator.pem"
    priv.write_bytes(
        operator.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    pub = tmp_path / "credential.pem"
    pub.write_bytes(export_public_key_pem(credential.public_key()))
    lineage_dir = tmp_path / "lineage"
    spine = LineageSpine(lineage_dir, run_id="fixture", hmac_key=load_or_create_audit_key())
    data = b"article-50 standalone fixture"
    (tmp_path / "a.txt").write_bytes(data)
    spine.record(
        artifact_path="a.txt",
        content=data,
        actor="fixture",
        step_id="w",
        model="",
        timestamp=1780315200,
    )
    unsigned = project_manifest(
        artifact_path="a.txt",
        entries=list(spine.iter_entries()),
        identity=ManifestIdentity(
            keyid=keyid_from_public_key(credential.public_key()), run_id="fixture"
        ),
    )
    raw = manifest_to_dict(sign_manifest(unsigned, signing_key=credential))
    (tmp_path / "a.txt.c2pa.json").write_text(json.dumps(raw), encoding="utf-8")
    path = build_article50_pack(
        since=date(2026, 6, 1),
        until=date(2026, 6, 1),
        org="offline",
        workdir=tmp_path,
        lineage_dir=lineage_dir,
        output_path=tmp_path / "pack.zip",
        operator_key_path=priv,
        credential_public_key=pub,
    )
    return path, export_public_key_pem(operator.public_key()).decode(), operator


def test_physical_metadata_and_detached_signature(source_pack, tmp_path):
    original, operator_pem, _ = source_pack
    assert verify_pack(original).ok
    with zipfile.ZipFile(original) as archive:
        assert verify_jws_detached(
            archive.read("pack-manifest.json"),
            archive.read("pack-manifest.json.sig").decode(),
            operator_pem,
            expected_kid="operator-pack-signer",
        )
        members = {name: archive.read(name) for name in archive.namelist()}
    changed = tmp_path / "modified.zip"
    changed.write_bytes(original.read_bytes())
    with zipfile.ZipFile(changed, "a") as archive:
        archive.comment = b"ordinary transport annotation"
    assert not verify_pack(changed).ok
    signature = members["pack-manifest.json.sig"]
    # Change a significant base64 digit while retaining a readable ZIP.
    symbol = signature.index(b"..") + 2
    members["pack-manifest.json.sig"] = (
        signature[:symbol]
        + (b"A" if signature[symbol : symbol + 1] != b"A" else b"B")
        + signature[symbol + 1 :]
    )
    with zipfile.ZipFile(changed, "w") as archive:
        for name, raw in members.items():
            archive.writestr(name, raw)
    verdict = verify_pack(changed)
    assert not verdict.ok
    assert "operator signature" in " ".join(verdict.errors)


def test_keyed_operator_cannot_substitute_for_credential_signature(source_pack, tmp_path):
    from bernstein.core.lineage.identity import sign_detached

    original, _, operator = source_pack
    with zipfile.ZipFile(original) as archive:
        payloads = {name: archive.read(name) for name in archive.namelist()}

    def canonical(obj):
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()

    name = next(n for n in payloads if n.startswith("credentials/"))
    sidecar = json.loads(payloads[name])
    del sidecar["signature_b64"]
    sidecar["signature_b64"] = base64.b64encode(operator.sign(canonical(sidecar))).decode()
    payloads[name] = json.dumps(sidecar).encode()
    manifest = json.loads(payloads["pack-manifest.json"])
    manifest["input_hashes"][name] = "sha256:" + hashlib.sha256(payloads[name]).hexdigest()
    del manifest["output_hash"]

    manifest["output_hash"] = "sha256:" + hashlib.sha256(canonical(manifest)).hexdigest()
    payloads["pack-manifest.json"] = canonical(manifest)
    pem = operator.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    payloads["pack-manifest.json.sig"] = sign_detached(
        payloads["pack-manifest.json"], pem, kid="operator-pack-signer"
    ).encode()
    changed = tmp_path / "synthetic-signature.zip"
    with zipfile.ZipFile(changed, "w") as archive:
        for member, raw in sorted(payloads.items()):
            info = zipfile.ZipInfo(member)
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, raw)
    verdict = verify_pack(changed)
    assert not verdict.ok
    assert "credential signature" in " ".join(verdict.errors)
