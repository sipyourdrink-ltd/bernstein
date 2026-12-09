"""Article 50 through the real credential producer, pack command and offline CLI."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import time
import venv
import zipfile
from pathlib import Path

import pytest
from click.testing import CliRunner
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from bernstein.cli.commands.compliance_cmd import compliance_group
from bernstein.cli.commands.credential_cmd import credential_group
from bernstein.core.lineage.spine import LineageSpine
from bernstein.core.security.audit import load_or_create_audit_key


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
    monkeypatch.setenv("BERNSTEIN_CREDENTIAL_SIGNING_KEY", str(tmp_path / "credential.key"))
    path = tmp_path / ".sdd" / "keys" / "operator.key"
    path.parent.mkdir(parents=True)
    signer = Ed25519PrivateKey.generate()
    path.write_bytes(
        signer.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return tmp_path


def record(root, filename, timestamp, *, run="run-a", credential="signed", content=None):
    data = content if content is not None else (filename + " fixture\n").encode()
    path = root / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    spine = LineageSpine(root / ".sdd/lineage", run_id=run, hmac_key=load_or_create_audit_key())
    spine.record(artifact_path=filename, content=data, actor="fixture", step_id="write", model="", timestamp=timestamp)
    if credential != "missing":
        result = CliRunner().invoke(credential_group, ["emit", filename, "--run-id", run, "--workdir", str(root)])
        assert result.exit_code == 0, result.output
        if credential == "unsigned":
            sidecar = root / (filename + ".c2pa.json")
            doc = json.loads(sidecar.read_bytes())
            doc["signature_b64"] = ""
            sidecar.write_text(json.dumps(doc))


def pack(root, output, *extra):
    return CliRunner().invoke(
        compliance_group,
        [
            "pack",
            "article-50",
            "--since",
            "2026-06-01",
            "--until",
            "2026-06-02",
            "--org",
            "Fixture Org",
            "--output",
            str(output),
            "--workdir",
            str(root),
            *extra,
        ],
    )


@pytest.fixture(scope="module")
def auditor_python(tmp_path_factory):
    """An actual offline venv containing the verifier and its already-installed dependencies."""
    root = tmp_path_factory.mktemp("article50-auditor")
    venv.EnvBuilder(with_pip=False).create(root)
    python = root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    packages = Path(
        subprocess.check_output(
            [python, "-I", "-c", "import sysconfig;print(sysconfig.get_path('purelib'))"], text=True
        ).strip()
    )
    module = Path(__file__).resolve().parents[2] / "verify_cli" / "bernstein_verify"
    shutil.copytree(module, packages / module.name)
    for name in ("click", "cryptography", "cffi", "_cffi_backend", "pycparser", "colorama"):
        spec = importlib.util.find_spec(name)
        if spec is None or spec.origin is None:
            continue
        origin = Path(spec.origin)
        if spec.submodule_search_locations:
            shutil.copytree(origin.parent, packages / name)
        else:
            shutil.copy2(origin, packages / origin.name)
    subprocess.run(
        [
            python,
            "-I",
            "-c",
            "import importlib.util; assert importlib.util.find_spec('bernstein') is None; import bernstein_verify",
        ],
        check=True,
    )
    return python


def offline_verify(bundle, python):
    return subprocess.run(
        [python, "-I", "-m", "bernstein_verify", "pack", str(bundle)],
        cwd=bundle.parent,
        capture_output=True,
        text=True,
        check=False,
    )


def test_window_lifecycle(workspace, monkeypatch, auditor_python):
    root = workspace
    record(root, "out/a.txt", 1780272000)
    record(root, "out/b.txt", 1780444799999999999, run="run-b")
    record(root, "out/missing.txt", 1780315200, credential="missing")
    record(root, "out/unsigned.txt", 1780401600, credential="unsigned")
    record(root, "out/before.txt", 1780271999)
    record(root, "out/after.txt", 1780444800000000000)
    first, second = root / "first.zip", root / "second.zip"
    with monkeypatch.context() as m:
        m.setattr(time, "time", lambda: 1788220800.0)
        built = pack(root, first)
        assert built.exit_code == 0, (built.output, built.exception)
    os.utime(root / "out/a.txt.c2pa.json", (100, 100))
    with monkeypatch.context() as m:
        m.setattr(time, "time", lambda: 1790812800.0)
        built = pack(root, second)
        assert built.exit_code == 0, (built.output, built.exception)
    assert first.read_bytes() == second.read_bytes()
    assert hashlib.sha256(first.read_bytes()).digest() == hashlib.sha256(second.read_bytes()).digest()
    with zipfile.ZipFile(first) as archive:
        evidence = json.loads(archive.read("article-50-evidence.json"))
        observed = {row["artifact_path"]: row["status"] for row in evidence["rows"]}
        assert observed == {
            "out/a.txt": "verified",
            "out/b.txt": "verified",
            "out/missing.txt": "missing_manifest",
            "out/unsigned.txt": "unsigned_manifest",
        }
        for row in evidence["rows"]:
            if row["status"] == "verified":
                assert archive.read(row["member"]) == (root / (row["artifact_path"] + ".c2pa.json")).read_bytes()
    checked = offline_verify(first, auditor_python)
    assert checked.returncode == 0, (checked.stdout, checked.stderr)
    assert json.loads(checked.stderr)["stats"]["gap_count"] == 2
    for marker in (b"Fixture Org", b"signature_b64"):
        altered = bytearray(first.read_bytes())
        pos = altered.index(marker)
        altered[pos] ^= 1
        second.write_bytes(altered)
        checked = offline_verify(second, auditor_python)
        assert checked.returncode == 1
        assert json.loads(checked.stderr)["ok"] is False


@pytest.mark.parametrize(
    ("credential", "timestamp", "reason"),
    [
        ("signed", 1780271999, "empty_window"),
        ("missing", 1780272000, "missing_manifest"),
        ("unsigned", 1780272000, "unsigned_manifest"),
    ],
)
def test_zero_verified_preserves_destination(workspace, credential, timestamp, reason):
    record(workspace, "out/note", timestamp, credential=credential)
    dest = workspace / "existing.zip"
    dest.write_bytes(b"previous")
    result = pack(workspace, dest)
    assert result.exit_code == 1, result.output
    assert reason in result.output
    assert dest.read_bytes() == b"previous"
    if credential == "missing":
        assert not (workspace / "credential.key").exists()


def test_later_sidecar_cannot_cover_earlier_version(workspace):
    record(workspace, "out/note", 1780272000, content=b"first")
    record(workspace, "out/note", 1780444800, content=b"later")
    result = pack(workspace, workspace / "unwritten.zip")
    assert result.exit_code == 1
    assert "version_mismatch" in result.output
    assert not (workspace / "unwritten.zip").exists()


def test_wrong_install_key_and_changed_asset_are_explicit_gaps(workspace):
    record(workspace, "out/note", 1780272000)
    dest = workspace / "unwritten.zip"
    wrong = workspace / "different-public.pem"
    wrong.write_bytes(
        Ed25519PrivateKey.generate()
        .public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    result = pack(workspace, dest, "--credential-public-key", str(wrong))
    assert result.exit_code == 1 and "invalid_credential" in result.output
    (workspace / "out/note").write_bytes(b"new content")
    result = pack(workspace, dest)
    assert result.exit_code == 1 and "invalid_credential" in result.output
    assert not dest.exists()


@pytest.mark.parametrize("prefix", [b"-----BEGIN", b"\n"])
def test_install_seed_is_always_raw_and_public_override_needs_no_seed(workspace, prefix):
    private = workspace / "credential.key"
    seed = prefix + os.urandom(31 - len(prefix)) + b"\n"
    private.write_bytes(seed)
    record(workspace, "out/note", 1780272000)
    first, second = workspace / "install.zip", workspace / "public.zip"
    result = pack(workspace, first)
    assert result.exit_code == 0, (result.output, result.exception)
    with zipfile.ZipFile(first) as archive:
        public = workspace / "credential-public.pem"
        public.write_bytes(archive.read("credential-public.pem"))
    private.unlink()
    unavailable = pack(workspace, second)
    assert unavailable.exit_code == 1 and "credential_key_unavailable" in unavailable.output
    assert not private.exists() and not second.exists()
    result = pack(workspace, second, "--credential-public-key", str(public))
    assert result.exit_code == 0, (result.output, result.exception)
    assert not private.exists()
    assert first.read_bytes() == second.read_bytes()


@pytest.mark.parametrize("wrong_format", ["operator_raw", "install_pem", "install_trailing_newline"])
def test_key_formats_fail_closed_without_replacing_pack(workspace, wrong_format):
    record(workspace, "out/note", 1780272000)
    operator = workspace / ".sdd/keys/operator.key"
    install = workspace / "credential.key"
    if wrong_format == "operator_raw":
        operator.write_bytes(install.read_bytes())
    elif wrong_format == "install_pem":
        # The same signing identity in another encoding must still be refused.
        install.write_bytes(
            Ed25519PrivateKey.from_private_bytes(install.read_bytes()).private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )
    else:
        with install.open("ab") as stream:
            stream.write(b"\n")
    dest = workspace / "existing.zip"
    dest.write_bytes(b"previous")
    result = pack(workspace, dest)
    assert result.exit_code == 1 and "Error:" in result.output
    assert dest.read_bytes() == b"previous"


@pytest.mark.parametrize("restore", ["empty_log", "prefix_log", "different_tip", "different_prefix", "different_key"])
def test_incomplete_restore_keeps_existing_pack(workspace, restore):
    root = workspace
    lineage = root / ".sdd/lineage"
    record(root, "healthy/a", 1780315200, run="healthy")
    other_prefix = (lineage / "healthy/spine.head").read_bytes()
    record(root, "healthy/b", 1780315200, run="healthy")
    record(root, "restored/a", 1780315200, run="restored")
    log, head = lineage / "restored/spine.jsonl", lineage / "restored/spine.head"
    prefix = log.read_bytes()
    record(root, "restored/b", 1780315200, run="restored")
    dest = root / "previous.zip"
    assert pack(root, dest).exit_code == 0
    original = dest.read_bytes()
    if restore == "empty_log":
        log.write_bytes(b"")
    elif restore == "prefix_log":
        log.write_bytes(prefix)
    elif restore == "different_tip":
        head.write_bytes((lineage / "healthy/spine.head").read_bytes())
    elif restore == "different_prefix":
        head.write_bytes(other_prefix)
    else:
        # Genuine head with identical content/count from an independently keyed install.
        other = LineageSpine(
            root / "second-install", run_id="restored", hmac_key=b"other-install-fixture".ljust(32, b".")
        )
        for artifact in ("restored/a", "restored/b"):
            other.record(
                artifact_path=artifact,
                content=(root / artifact).read_bytes(),
                actor="fixture",
                step_id="write",
                model="",
                timestamp=1780315200,
            )
        assert json.loads(other.head_path.read_bytes())["head_hash"] == json.loads(head.read_bytes())["head_hash"]
        head.write_bytes(other.head_path.read_bytes())
    result = pack(root, dest)
    assert result.exit_code == 1, result.output
    assert "source_unavailable" in result.output
    assert dest.read_bytes() == original


def test_snapshot_accepts_stale_prefix_head_and_legacy_absent_head(workspace):
    root = workspace
    record(root, "out/first", 1780315200)
    head = root / ".sdd/lineage/run-a/spine.head"
    first_head = head.read_bytes()
    record(root, "out/second", 1780315200)
    dest = root / "complete.zip"
    assert pack(root, dest).exit_code == 0
    original = dest.read_bytes()
    head.write_bytes(first_head)
    assert pack(root, dest).exit_code == 0
    assert dest.read_bytes() == original
    head.unlink()
    assert pack(root, dest).exit_code == 0
    assert dest.read_bytes() == original


def test_append_between_head_and_log_reads_is_included(workspace, monkeypatch):
    from bernstein.core.persistence import anchored_read

    root = workspace
    record(root, "out/first", 1780315200)
    read = anchored_read.read_contained_regular_file
    appended = False

    def append_after_head(*args, **kwargs):
        nonlocal appended
        data = read(*args, **kwargs)
        if not appended and args[1] == "run-a/spine.head":
            appended = True
            record(root, "out/second", 1780315200)
        return data

    monkeypatch.setattr(anchored_read, "read_contained_regular_file", append_after_head)
    dest = root / "complete.zip"
    result = pack(root, dest)
    assert result.exit_code == 0, (result.output, result.exception)
    assert appended
    with zipfile.ZipFile(dest) as archive:
        rows = json.loads(archive.read("article-50-evidence.json"))["rows"]
        assert [row["artifact_path"] for row in rows] == ["out/first", "out/second"]
