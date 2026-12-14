"""Integration test: the volunteer hub survives a process restart and recovers state.

Proves the durability contract: a submission made before a process kill is still
visible after a restart when both processes share the same lease-store path.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from bernstein.core.volunteer.lease_store import LeaseStore

pytestmark = [pytest.mark.integration, pytest.mark.slow]

# Reasonable timeout for hub startup + first health check
HUB_START_TIMEOUT = 15.0


def _make_keypair() -> tuple[Ed25519PrivateKey, bytes]:
    private = Ed25519PrivateKey.generate()
    public = private.public_key()
    pem = public.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private, pem


def _enroll(client: httpx.Client, pubkey_pem: bytes) -> str:
    resp = client.post(
        "/volunteer/enroll",
        json={"public_key_pem": pubkey_pem.decode("ascii")},
    )
    assert resp.status_code == 201, f"enroll failed: {resp.text}"
    return resp.json()["worker_id"]


def _claim(client: httpx.Client, task_id: str, worker_id: str, ttl: int = 300) -> None:
    resp = client.post(
        f"/volunteer/tasks/{task_id}/claim",
        json={"worker_id": worker_id, "ttl_seconds": ttl},
    )
    assert resp.status_code == 201, f"claim failed: {resp.text}"


def _submit(
    client: httpx.Client,
    task_id: str,
    worker_id: str,
    bundle_digest: str = "sha256:testdigest",
    location: str = "https://example.com/bundle.tar.gz",
) -> None:
    resp = client.post(
        f"/volunteer/tasks/{task_id}/submit",
        json={
            "worker_id": worker_id,
            "bundle_digest": bundle_digest,
            "location": location,
        },
    )
    assert resp.status_code == 200, f"submit failed: {resp.text}"


def _wait_for_hub(url: str, process: subprocess.Popen[bytes], phase: str) -> None:
    started = time.monotonic()
    deadline = started + HUB_START_TIMEOUT
    last_probe = "no response observed"
    with httpx.Client(timeout=3.0) as client:
        while (remaining := deadline - time.monotonic()) > 0 and process.poll() is None:
            try:
                response = client.get(f"{url}/healthz", timeout=min(3.0, remaining))
                if response.status_code == 200:
                    return
                last_probe = f"HTTP {response.status_code}"
            except (httpx.ConnectError, httpx.RemoteProtocolError, OSError) as exc:
                last_probe = f"{type(exc).__name__}: {exc}"
            except httpx.RequestError as exc:
                exc.add_note(f"{phase} hub GET {url}/healthz failed after {time.monotonic() - started:.2f}s")
                raise
            time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
    elapsed = time.monotonic() - started
    raise AssertionError(f"{phase} hub failed readiness after {elapsed:.2f}s; last /healthz probe: {last_probe}")


def _log_tail(path: Path) -> str:
    with path.open("rb") as stream:
        size = stream.seek(0, 2)
        stream.seek(max(0, size - 4096))
        return stream.read(4096).decode("utf-8", errors="replace") or "(empty)"


@contextmanager
def _running_hub(lease_store_path: Path, url: str, phase: str) -> Iterator[None]:
    # Root-level logging and telemetry opt-ins need the full CLI entry point.
    if "BERNSTEIN_LOG_JSON" in os.environ or "BERNSTEIN_TELEMETRY_DSN" in os.environ:
        launcher = ["-m", "bernstein", "volunteer"]
    else:
        launcher = [
            "-c",
            "from bernstein.cli.commands.volunteer_cmd import volunteer_group\nvolunteer_group()",
        ]
    stdout_path = lease_store_path.parent / f"{phase}-hub.stdout"
    stderr_path = lease_store_path.parent / f"{phase}-hub.stderr"
    with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
        process = subprocess.Popen(
            [
                sys.executable,
                *launcher,
                "hub",
                "--host",
                "127.0.0.1",
                "--port",
                "18765",
                "--lease-store",
                str(lease_store_path),
            ],
            stdout=stdout,
            stderr=stderr,
        )
    failure: BaseException | None = None
    try:
        _wait_for_hub(url, process, phase)
        yield
    except BaseException as exc:
        failure = exc
        code = process.poll()
        state = "still running" if code is None else f"exit code {code}"
        exc.add_note(f"{phase} hub PID {process.pid} before cleanup: {state}")
        raise
    finally:
        try:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        except (OSError, subprocess.SubprocessError) as cleanup_error:
            if failure is None:
                raise
            failure.add_note(f"{phase} hub cleanup: {cleanup_error}")
        if failure is not None:
            for path in (stdout_path, stderr_path):
                try:
                    failure.add_note(f"{path.name} tail:\n{_log_tail(path)}")
                except OSError as log_error:
                    failure.add_note(f"{path.name} unavailable: {log_error}")


class TestHubDurability:
    """Hub process lifecycle — restart survival."""

    def test_restart_survives_submission(self, tmp_path: Path) -> None:
        """A submission made before a kill is still present after restart.

        Sequence:
        1. Start hub process with a temp lease store path.
        2. Enroll, claim, submit task t-restart-durable.
        3. Kill hub process.
        4. Restart hub pointing at the same lease store.
        5. Assert the submission is still visible.
        """
        lease_store_path = tmp_path / "leases.jsonl"
        url = "http://127.0.0.1:18765"

        with _running_hub(lease_store_path, url, "initial"):
            with httpx.Client(base_url=url, timeout=10.0) as client:
                _, pubkey_pem = _make_keypair()
                worker_id = _enroll(client, pubkey_pem)
                _claim(client, "t-restart-durable", worker_id)
                _submit(client, "t-restart-durable", worker_id)

        # The hub is dead. Verify the lease store file was written.
        assert lease_store_path.exists(), "lease store file was not created"

        with _running_hub(lease_store_path, url, "restarted"):
            with httpx.Client(base_url=url, timeout=10.0) as client:
                # Re-enroll with the same keypair (idempotent → same worker_id).
                enrolled_worker_id = _enroll(client, pubkey_pem)
                assert enrolled_worker_id == worker_id

            # Verify the submission survived by reading the replayed store directly.
            store = LeaseStore(lease_store_path)
            lease = store.lease_for("t-restart-durable")
            assert lease is not None, "task lease not found after restart"
            assert lease.submission is not None, "submission was lost after restart"
            assert lease.submission.bundle_digest == "sha256:testdigest"
            assert lease.submission.location == "https://example.com/bundle.tar.gz"
            assert lease.worker_id == worker_id, f"worker_id mismatch: lease={lease.worker_id} vs expected={worker_id}"
