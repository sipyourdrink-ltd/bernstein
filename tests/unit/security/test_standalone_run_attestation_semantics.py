"""The standalone verifier re-derives a run-attestation receipt's whole-run claim."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import sys
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from bernstein.core.security.run_attestation_receipt import (
    build_run_attestation_receipt,
    verify_run_attestation_projection,
)
from bernstein.core.security.run_closure import close_run
from tests.support.run_attestation import HMAC_KEY
from tests.support.run_attestation import anchored_provider as _anchored_provider
from tests.support.run_attestation import intent as _intent
from tests.support.run_attestation import kms as _kms

REPO_ROOT = Path(__file__).resolve().parents[3]
VERIFIER_SCRIPT = REPO_ROOT / "tools" / "verify_audit_receipt.py"


def _standalone(path: Path, *args: str) -> tuple[int, str]:
    spec = importlib.util.spec_from_file_location("verify_audit_receipt_run_attestation", VERIFIER_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        rc = module.main(["--receipt", str(path), "--allow-unpinned-key", *args])
    return rc, stdout.getvalue()


def _write(tmp_path: Path, name: str, receipt: dict[str, Any]) -> Path:
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    return path


async def _build(tmp_path: Path, *, close: str | None, formats: tuple[str, ...] | None = None) -> dict[str, Any]:
    provider = _anchored_provider(tmp_path)
    await provider.prepare_dispatch(_intent())
    if close == "journal":
        close_run(
            chain=provider.chain,
            run_id="run-1",
            outcome="completed",
            actor="orchestrator",
            run_journal_head="1" * 64,
            run_journal_event_count=4,
        )
    elif close == "ledger":
        close_run(
            chain=provider.chain,
            run_id="run-1",
            outcome="completed",
            actor="run_service",
            work_ledger_head="2" * 64,
            work_ledger_entry_count=4,
        )
    elif close == "later":
        close_run(
            chain=provider.chain,
            run_id="run-1",
            outcome="completed",
            actor="orchestrator",
            run_journal_head="1" * 64,
            run_journal_event_count=4,
        )
        provider.chain.log(
            event_type="run.progress",
            actor="agent-1",
            resource_type="run",
            resource_id="run-1",
            details={"run_id": "run-1"},
        )
    kwargs: dict[str, Any] = {"formats": formats} if formats is not None else {}
    receipt = build_run_attestation_receipt(
        tmp_path / "audit",
        run_id="run-1",
        key=HMAC_KEY,
        kms_adapter=_kms(tmp_path / "signing"),
        write=False,
        **kwargs,
    )
    return json.loads(json.dumps(receipt.receipt))


def _upgrade(receipt: dict[str, Any]) -> dict[str, Any]:
    mutated = deepcopy(receipt)
    mutated["run_attestation"]["whole_run_verdict"] = "complete"
    mutated["run_attestation"]["provisional"] = False
    return mutated


@pytest.mark.asyncio
@pytest.mark.parametrize("close", [None, "journal", "ledger", "later"])
async def test_honest_projections_still_pass(tmp_path: Path, close: str | None) -> None:
    receipt = await _build(tmp_path, close=close)
    assert verify_run_attestation_projection(receipt).ok
    rc, output = _standalone(_write(tmp_path, "honest", receipt))
    assert rc == 0, output
    assert "[PASS] run_attestation" in output


@pytest.mark.asyncio
async def test_unsigned_complete_upgrade_without_closure_is_refused(tmp_path: Path) -> None:
    receipt = await _build(tmp_path, close=None)
    assert receipt["run_attestation"]["whole_run_verdict"] == "observed"
    forged = _upgrade(receipt)
    assert not verify_run_attestation_projection(forged).ok
    rc, output = _standalone(_write(tmp_path, "forged", forged))
    assert rc == 1, output
    assert "[FAIL] run_attestation" in output
    assert "not derived from retained closure evidence" in output
    assert "differs from the signed in-toto predicate" in output


@pytest.mark.asyncio
@pytest.mark.parametrize("close", ["ledger", "later"])
async def test_complete_upgrade_over_non_completing_closure_is_refused(tmp_path: Path, close: str) -> None:
    forged = _upgrade(await _build(tmp_path, close=close))
    rc, output = _standalone(_write(tmp_path, "forged", forged))
    assert rc == 1, output
    assert "[FAIL] run_attestation" in output


@pytest.mark.asyncio
async def test_cose_only_receipt_upgrade_is_refused_by_rederivation(tmp_path: Path) -> None:
    receipt = await _build(tmp_path, close=None, formats=("cose",))
    assert "intoto" not in receipt["formats"]
    rc, output = _standalone(_write(tmp_path, "honest-cose", receipt))
    assert rc == 0, output
    rc, output = _standalone(_write(tmp_path, "forged-cose", _upgrade(receipt)))
    assert rc == 1, output
    assert "not derived from retained closure evidence" in output


@pytest.mark.asyncio
async def test_provisional_or_boundary_flip_alone_is_refused(tmp_path: Path) -> None:
    closed = await _build(tmp_path, close="journal")
    flipped = deepcopy(closed)
    flipped["run_attestation"]["provisional"] = True
    rc, output = _standalone(_write(tmp_path, "prov", flipped))
    assert rc == 1, output

    relabelled = deepcopy(closed)
    relabelled["run_attestation"]["terminal_boundary"] = "0" * 64
    rc, output = _standalone(_write(tmp_path, "boundary", relabelled))
    assert rc == 1, output


@pytest.mark.asyncio
@pytest.mark.parametrize("relabel", [False, True])
async def test_dropping_the_projection_block_is_refused(tmp_path: Path, relabel: bool) -> None:
    receipt = await _build(tmp_path, close=None)
    statement = json.loads(base64.b64decode(receipt["formats"]["intoto"]["payload"]))
    assert statement["predicateType"] == receipt["receipt_type"]
    dropped = deepcopy(receipt)
    del dropped["run_attestation"]
    if relabel:
        dropped["receipt_type"] = "https://bernstein.run/attestations/audit-receipt/v1"
    rc, output = _standalone(_write(tmp_path, "dropped", dropped))
    assert rc == 1, output
    assert "projection is missing" in output


@pytest.mark.asyncio
async def test_verify_cli_reimplementation_refuses_the_same_upgrade(tmp_path: Path) -> None:
    import os
    import subprocess

    receipt = await _build(tmp_path, close=None)
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "verify_cli"))
    for name, document, expected in (("honest", receipt, 0), ("forged", _upgrade(receipt), 1)):
        path = _write(tmp_path, f"cli-{name}", document)
        proc = subprocess.run(
            [sys.executable, "-m", "bernstein_verify_receipt", "verify", str(path), "--allow-unpinned-key"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert proc.returncode == expected, proc.stdout + proc.stderr


@pytest.mark.asyncio
async def test_plain_audit_receipt_is_not_subject_to_the_projection_check(tmp_path: Path) -> None:
    vector = REPO_ROOT / "tests" / "fixtures" / "receipt-vectors" / "valid-receipt.json"
    pubkey = REPO_ROOT / "tests" / "fixtures" / "receipt-vectors" / "valid-receipt-key.pem"
    rc, output = _standalone(vector, "--public-key", str(pubkey))
    assert rc == 0, output
    assert "run_attestation" not in output
