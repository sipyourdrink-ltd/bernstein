"""Auth-model lock for the local ``bernstein gui serve`` browser seed.

The GUI CLI seeds the operator's browser with the bearer the SPA needs
(``_resolve_local_open_url`` in :mod:`bernstein.gui.cli`). These server-side
tests pin *which* bearer that must be, and prove the fix does not weaken the
startup posture:

* The SPA's data panels poll the SSO-gated *general* API
  (``/api/v1/agents`` / ``/api/v1/tasks`` / ...). That surface is unlocked
  only by the process ``BERNSTEIN_AUTH_TOKEN`` bearer - so that is the token
  the browser seed carries.
* A #2366 dashboard scoped token unlocks only the ``/api/v1/dashboard/*``
  mirror, *not* the general routes - so seeding a dashboard token would not
  fix the panel 401s.
* An external, tokenless ``/api/v1/*`` request still 401s (posture unchanged).

Network-free: :class:`fastapi.testclient.TestClient` drives ``create_app()``
in-process; no port is bound.
"""

from __future__ import annotations

import os
import stat
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse

from bernstein.core.server.dashboard_tokens import (
    SCOPE_OPERATOR,
    DashboardTokenRegistry,
    resolve_dashboard_hmac_key,
)
from bernstein.gui import cli as gui_cli

# The suite disables auth by default (autouse ``_disable_auth_for_tests``);
# these tests assert the real enforced posture, so opt back into auth.
pytestmark = pytest.mark.auth_enabled


@pytest.fixture(autouse=True)
def _isolate_minted_bearer_env() -> Iterator[None]:
    """Restore ``BERNSTEIN_AUTH_TOKEN`` to its pre-test state after each test.

    ``serve()`` exports the minted bearer via a raw ``os.environ`` assignment,
    which ``monkeypatch`` teardown cannot undo when the key was absent before
    the test (``delenv(raising=False)`` records no undo action). Without this
    guard the minted token leaks into later randomly-ordered tests in the same
    session.
    """
    before = os.environ.get("BERNSTEIN_AUTH_TOKEN")
    yield
    if before is None:
        os.environ.pop("BERNSTEIN_AUTH_TOKEN", None)
    else:
        os.environ["BERNSTEIN_AUTH_TOKEN"] = before


def _build_app(sdd: Path):
    """create_app() + GUI mount rooted at an isolated ``.sdd`` dir."""
    from bernstein.core.server.server_app import create_app
    from bernstein.gui import mount

    (sdd / "runtime").mkdir(parents=True, exist_ok=True)
    app = create_app(jsonl_path=sdd / "runtime" / "tasks.jsonl")
    mount(app)
    return app


def test_dashboard_token_does_not_unlock_general_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A #2366 dashboard token opens /dashboard only, never the SPA's data routes."""
    monkeypatch.delenv("BERNSTEIN_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("BERNSTEIN_DASHBOARD_PASSWORD", raising=False)
    sdd = tmp_path / ".sdd"

    # Issue an operator dashboard token into the same journal + key the app
    # resolves, so the app's registry validates it.
    (sdd / "auth").mkdir(parents=True, exist_ok=True)
    key = resolve_dashboard_hmac_key(sdd)
    reg = DashboardTokenRegistry(sdd / "auth" / "dashboard_tokens.jsonl", hmac_key=key)
    raw_dash, _ = reg.issue(principal="local-operator", scope=SCOPE_OPERATOR, now=int(time.time()))
    dash_hdr = {"Authorization": f"Bearer {raw_dash}"}

    app = _build_app(sdd)
    with TestClient(app) as c:
        # SPA data route: tokenless AND dashboard-token both 401 (SSO-gated).
        assert c.get("/api/v1/agents").status_code == 401
        assert c.get("/api/v1/agents", headers=dash_hdr).status_code == 401
        # The dashboard surface the token actually governs: 200 with it.
        assert c.get("/api/v1/dashboard/data", headers=dash_hdr).status_code == 200


def test_legacy_token_unlocks_spa_and_posture_holds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """BERNSTEIN_AUTH_TOKEN (the seeded bearer) unlocks the SPA; tokenless still 401s."""
    monkeypatch.setenv("BERNSTEIN_AUTH_TOKEN", "legacy-secret-xyz")
    sdd = tmp_path / ".sdd"

    app = _build_app(sdd)
    with TestClient(app) as c:
        # Posture unchanged: an external, tokenless request still 401s.
        assert c.get("/api/v1/agents").status_code == 401
        assert c.get("/api/v1/agents", headers={"Authorization": "Bearer wrong"}).status_code == 401
        # The exact bearer the local seed injects returns 200 on the SPA's route.
        assert c.get("/api/v1/agents", headers={"Authorization": "Bearer legacy-secret-xyz"}).status_code == 200
        assert c.get("/api/v1/tasks", headers={"Authorization": "Bearer legacy-secret-xyz"}).status_code == 200


# ---------------------------------------------------------------------------
# Loopback auto-mint: `gui serve` unlocks the SPA with zero operator steps
# ---------------------------------------------------------------------------
#
# The bug: with dashboard auth *configured* (a #2366 scoped token or a
# password) but no ``BERNSTEIN_AUTH_TOKEN`` in the environment, a loopback
# ``gui serve`` opened ``/ui/`` with no bearer - the shell loaded (200) but
# every ``/api/v1/*`` panel call 401'd, because a dashboard scoped token does
# not unlock the general API. The fix mints a bearer on
# loopback when none is supplied, exports it *before* ``create_app`` so the
# general API accepts it, and seeds the same token into the opened browser
# URL fragment. These end-to-end tests drive the real ``serve`` command.


def _capture_uvicorn_app(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Replace ``uvicorn.run`` with a no-op that captures the served app."""
    import uvicorn

    apps: list[Any] = []

    def _fake_run(app: Any, **kwargs: Any) -> None:
        del kwargs
        apps.append(app)

    monkeypatch.setattr(uvicorn, "run", _fake_run)
    return apps


def test_serve_loopback_configured_mints_and_seeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Configured-loopback + no BERNSTEIN_AUTH_TOKEN: mint + export + seed browser."""
    monkeypatch.delenv("BERNSTEIN_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("BERNSTEIN_DASHBOARD_PASSWORD", raising=False)
    monkeypatch.chdir(tmp_path)

    sdd = tmp_path / ".sdd"
    # Configure dashboard auth: a pre-issued operator token in the #2366
    # journal (so posture is "configured", not "generate"). This is the exact
    # bug scenario - dashboard auth is set up, but no general-API bearer is.
    key = resolve_dashboard_hmac_key(sdd)
    reg = DashboardTokenRegistry(sdd / "auth" / "dashboard_tokens.jsonl", hmac_key=key)
    reg.issue(principal="alice", scope=SCOPE_OPERATOR, now=1000)
    records_before = len(reg.records())

    apps = _capture_uvicorn_app(monkeypatch)
    import webbrowser

    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda u, *a, **k: opened.append(u) or True)

    result = CliRunner().invoke(gui_cli.serve, ["--host", "127.0.0.1", "--port", "8052"])
    assert result.exit_code == 0, result.output

    # (a) A bearer was minted and exported so create_app resolves it.
    minted = os.environ.get("BERNSTEIN_AUTH_TOKEN", "")
    assert minted, "no operator bearer was minted for the loopback general API"
    # The mint is a standalone bearer - it must NOT pollute the
    # #2366 dashboard journal (that stays at its configured count).
    assert len(reg.records()) == records_before

    # create_app (built inside serve with the minted env) accepts the bearer
    # on the SPA's general route; an external tokenless request still 401s.
    app = apps[0]
    with TestClient(app, base_url="http://127.0.0.1:8052") as c:
        assert c.get("/api/v1/agents").status_code == 401
        assert c.get("/api/v1/agents", headers={"Authorization": f"Bearer {minted}"}).status_code == 200

    # (b) The opened URL is the onboarding URL carrying that exact token.
    assert opened == [f"http://127.0.0.1:8052/ui/#t={minted}"]
    # The token rides only the browser fragment, never the console output.
    assert minted not in result.output


def test_serve_non_loopback_configured_never_auto_mints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A routable bind must never auto-mint a bearer or seed a token-bearing URL."""
    monkeypatch.delenv("BERNSTEIN_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("BERNSTEIN_DASHBOARD_PASSWORD", raising=False)
    monkeypatch.chdir(tmp_path)

    sdd = tmp_path / ".sdd"
    # Configure auth so the non-loopback bind is allowed to start at all.
    key = resolve_dashboard_hmac_key(sdd)
    reg = DashboardTokenRegistry(sdd / "auth" / "dashboard_tokens.jsonl", hmac_key=key)
    reg.issue(principal="alice", scope=SCOPE_OPERATOR, now=1000)

    _capture_uvicorn_app(monkeypatch)
    import webbrowser

    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda u, *a, **k: opened.append(u) or True)

    # No --no-open: the auto-open path IS exercised, yet a routable bind still
    # must not mint a bearer nor seed a token-bearing URL.
    result = CliRunner().invoke(gui_cli.serve, ["--host", "0.0.0.0", "--port", "8052"])
    assert result.exit_code == 0, result.output
    # No bearer minted on a routable interface, even with no token supplied.
    assert not os.environ.get("BERNSTEIN_AUTH_TOKEN"), "must not auto-mint on a non-loopback bind"
    # If a browser was opened at all, it carried no token fragment.
    assert all("#t=" not in u for u in opened), opened


@pytest.mark.parametrize("flag", ["--no-open", "--dev"])
def test_serve_no_open_and_dev_loopback_mint_api_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    """Loopback --no-open and --dev mint/export BERNSTEIN_AUTH_TOKEN for the SPA."""
    monkeypatch.delenv("BERNSTEIN_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("BERNSTEIN_DASHBOARD_PASSWORD", raising=False)
    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
    (tmp_path / ".sdd").mkdir()
    monkeypatch.chdir(tmp_path)

    apps = _capture_uvicorn_app(monkeypatch)
    result = CliRunner().invoke(gui_cli.serve, [flag, "--host", "127.0.0.1", "--port", "8052"])
    assert result.exit_code == 0, result.output

    minted = os.environ.get("BERNSTEIN_AUTH_TOKEN", "")
    assert minted, f"expected BERNSTEIN_AUTH_TOKEN minted under {flag}"
    token_file = tmp_path / ".sdd" / "runtime" / "auth.token"
    assert token_file.is_file()
    assert token_file.stat().st_mode & 0o777 == 0o600
    assert token_file.read_text(encoding="utf-8").strip() == minted
    assert ".sdd/runtime/auth.token" in result.output or str(token_file) in result.output
    assert minted not in result.output
    assert "only in /dashboard/review-board" in result.output

    with TestClient(apps[0], base_url="http://127.0.0.1:8052") as c:
        for path in ("/api/v1/agents", "/api/v1/tasks", "/api/v1/gui-meta"):
            assert c.get(path).status_code == 401
            assert c.get(path, headers={"Authorization": f"Bearer {minted}"}).status_code == 200


def test_serve_loopback_uninit_dir_no_sdd_pollution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """gui serve --no-open in an empty dir must not create .sdd/a2a, agent_identities, or runtime token."""
    monkeypatch.delenv("BERNSTEIN_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("BERNSTEIN_DASHBOARD_PASSWORD", raising=False)
    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
    monkeypatch.chdir(tmp_path)

    apps = _capture_uvicorn_app(monkeypatch)
    result = CliRunner().invoke(gui_cli.serve, ["--no-open", "--host", "127.0.0.1", "--port", "8052"])
    assert result.exit_code == 0, result.output
    assert not (tmp_path / ".sdd" / "a2a").exists()
    assert not (tmp_path / ".sdd" / "auth" / "agent_identities").exists()
    assert not (tmp_path / ".sdd" / "runtime" / "auth.token").exists()

    minted = os.environ.get("BERNSTEIN_AUTH_TOKEN", "")
    assert minted
    assert "BERNSTEIN_AUTH_TOKEN is active only in process env" in result.output
    assert "must be supplied explicitly" in result.output
    assert "paste BERNSTEIN_AUTH_TOKEN" not in result.output
    assert minted not in result.output
    with TestClient(apps[0], base_url="http://127.0.0.1:8052") as c:
        assert c.get("/api/v1/tasks").status_code == 401
        assert c.get("/api/v1/tasks", headers={"Authorization": f"Bearer {minted}"}).status_code == 200


@pytest.mark.parametrize("flag", ["--no-open", "--dev"])
def test_serve_loopback_non_tty_without_sdd_warns_explicit_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    """Non-interactive serve outside .sdd/ warns that BERNSTEIN_AUTH_TOKEN is process-env-only."""
    monkeypatch.delenv("BERNSTEIN_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("BERNSTEIN_DASHBOARD_PASSWORD", raising=False)
    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
    monkeypatch.chdir(tmp_path)

    apps = _capture_uvicorn_app(monkeypatch)
    result = CliRunner().invoke(gui_cli.serve, [flag, "--host", "127.0.0.1", "--port", "8052"])
    assert result.exit_code == 0, result.output
    minted = os.environ.get("BERNSTEIN_AUTH_TOKEN", "")
    assert minted
    assert not (tmp_path / ".sdd" / "runtime" / "auth.token").exists()
    assert "BERNSTEIN_AUTH_TOKEN is active only in process env" in result.output
    assert "must be supplied explicitly" in result.output
    assert "paste BERNSTEIN_AUTH_TOKEN" not in result.output
    assert minted not in result.output
    with TestClient(apps[0], base_url="http://127.0.0.1:8052") as c:
        assert c.get("/api/v1/tasks").status_code == 401
        assert c.get("/api/v1/tasks", headers={"Authorization": f"Bearer {minted}"}).status_code == 200


def test_serve_unconfigured_non_loopback_and_tunnel_never_auto_mint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unconfigured 0.0.0.0 exits non-zero; --tunnel never auto-mints BERNSTEIN_AUTH_TOKEN."""
    monkeypatch.delenv("BERNSTEIN_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("BERNSTEIN_DASHBOARD_PASSWORD", raising=False)
    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
    monkeypatch.chdir(tmp_path)

    apps = _capture_uvicorn_app(monkeypatch)
    res_unconf = CliRunner().invoke(gui_cli.serve, ["--host", "0.0.0.0", "--no-open"])
    assert res_unconf.exit_code != 0
    assert apps == []
    assert not os.environ.get("BERNSTEIN_AUTH_TOKEN")

    from bernstein.core.tunnels.protocol import TunnelHandle, TunnelProvider
    from bernstein.core.tunnels.registry import TunnelRegistry

    class _FakeTunnel(TunnelProvider):
        name = "cloudflared"
        binary = "cloudflared"

        def detect(self) -> Any:  # pragma: no cover
            raise NotImplementedError

        def start(self, port: int, name: str) -> TunnelHandle:
            return TunnelHandle(name=name, provider="cloudflared", port=port, public_url="https://t.example", pid=0)

        def stop(self, name: str) -> None:
            return None

    monkeypatch.setattr(gui_cli, "PASSPHRASE_FILE", tmp_path / "passphrase")
    killed_pids: list[tuple[int, int]] = []

    def _record_kill(pid: int, sig: int) -> None:
        killed_pids.append((pid, sig))

    monkeypatch.setattr(os, "kill", _record_kill)

    def _build_reg() -> Any:
        reg = TunnelRegistry(state_path=tmp_path / "tunnels.json")
        reg.register(_FakeTunnel())
        return reg

    monkeypatch.setattr(gui_cli, "_build_tunnel_registry", _build_reg)
    res_tunnel = CliRunner().invoke(
        gui_cli.serve,
        ["--host", "127.0.0.1", "--minimal", "--no-open", "--tunnel", "--tunnel-provider", "cloudflared"],
    )
    assert res_tunnel.exit_code == 0, res_tunnel.output
    assert not os.environ.get("BERNSTEIN_AUTH_TOKEN")
    assert killed_pids == []

    import webbrowser

    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda u, *a, **k: opened.append(u) or True)
    res_tunnel_default = CliRunner().invoke(
        gui_cli.serve,
        ["--host", "127.0.0.1", "--port", "8052", "--tunnel", "--tunnel-provider", "cloudflared"],
    )
    assert res_tunnel_default.exit_code == 0, res_tunnel_default.output
    assert not os.environ.get("BERNSTEIN_AUTH_TOKEN")
    assert opened == []
    assert apps, "expected uvicorn.run to receive the tunnel app"
    with TestClient(apps[-1], base_url="http://evil.example:8052") as tunnel_client:
        assert tunnel_client.get("/ui/").status_code == 200


def test_serve_explicit_env_token_ignores_stale_token_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When BERNSTEIN_AUTH_TOKEN is set explicitly, stale .sdd/runtime/auth.token is not printed."""
    from bernstein.core.run_auth_token import persist_run_auth_token

    monkeypatch.delenv("BERNSTEIN_DASHBOARD_PASSWORD", raising=False)
    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
    (tmp_path / ".sdd").mkdir()
    persist_run_auth_token(tmp_path, "stale-old-token")
    monkeypatch.setenv("BERNSTEIN_AUTH_TOKEN", "explicit-override-token")
    monkeypatch.chdir(tmp_path)

    _capture_uvicorn_app(monkeypatch)
    res = CliRunner().invoke(gui_cli.serve, ["--no-open", "--host", "127.0.0.1", "--port", "8052"])
    assert res.exit_code == 0, res.output
    assert ".sdd/runtime/auth.token" not in res.output
    assert "BERNSTEIN_AUTH_TOKEN" in res.output
    assert "explicit-override-token" not in res.output


def test_negative_security_guards_on_loopback_gui_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify #2366 scope separation, /docs closure, CORS/XFF/Host rejection, and WS admission."""
    from bernstein.core.server.dashboard_tokens import SCOPE_VIEWER

    monkeypatch.delenv("BERNSTEIN_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("BERNSTEIN_DASHBOARD_PASSWORD", raising=False)
    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
    sdd = tmp_path / ".sdd"
    key = resolve_dashboard_hmac_key(sdd)
    reg = DashboardTokenRegistry(sdd / "auth" / "dashboard_tokens.jsonl", hmac_key=key)
    viewer_tok, _ = reg.issue(principal="v", scope=SCOPE_VIEWER, now=1000)
    operator_tok, _ = reg.issue(principal="o", scope=SCOPE_OPERATOR, now=1001)

    monkeypatch.chdir(tmp_path)
    apps = _capture_uvicorn_app(monkeypatch)
    res = CliRunner().invoke(gui_cli.serve, ["--no-open", "--host", "127.0.0.1", "--port", "8052"])
    assert res.exit_code == 0, res.output
    minted = os.environ["BERNSTEIN_AUTH_TOKEN"]
    app = apps[0]

    with TestClient(app, base_url="http://127.0.0.1:8052") as c:
        for dash_tok in (viewer_tok, operator_tok):
            hdr = {"Authorization": f"Bearer {dash_tok}"}
            for route in (
                "/api/v1/tasks",
                "/api/v1/agents",
                "/api/v1/events",
                "/api/v1/tasks/t-1/detail",
                "/api/v1/tasks/t-1/diff",
                "/api/v1/tasks/t-1/trace",
                "/api/v1/tasks/t-1/logs/stream",
            ):
                assert c.get(route, headers=hdr).status_code == 401

        for doc_path in ("/docs", "/redoc", "/openapi.json"):
            assert c.get(doc_path).status_code == 401
            assert c.get(doc_path, headers={"Authorization": f"Bearer {minted}"}).status_code in (200, 307)

        cors_resp = c.get("/api/v1/tasks", headers={"Origin": "https://evil.example"})
        assert cors_resp.status_code == 401
        assert "access-control-allow-origin" not in {k.lower() for k in cors_resp.headers}

        xff_resp = c.post(
            "/api/v1/tasks",
            json={"title": "x", "description": "x", "role": "backend"},
            headers={"X-Forwarded-For": "127.0.0.1"},
        )
        assert xff_resp.status_code == 401

        assert c.get("/ui/", headers={"Host": "testserver"}).status_code == 403
        assert c.get("/ui/", headers={"Host": "evil.example:8052"}).status_code == 403
        assert (
            c.post(
                "/api/v1/tasks",
                json={"title": "x", "description": "x", "role": "backend"},
                headers={"Host": "evil.example:8052", "Authorization": f"Bearer {minted}"},
            ).status_code
            == 403
        )

        with pytest.raises(WebSocketDenialResponse) as ws_unauth:
            with c.websocket_connect("/ws"):
                pass
        assert ws_unauth.value.status_code in (401, 403)
        with pytest.raises(WebSocketDenialResponse) as ws_host:
            with c.websocket_connect(
                "/ws",
                headers={"Host": "evil.example:8052", "Authorization": f"Bearer {minted}"},
            ):
                pass
        assert ws_host.value.status_code == 403

    import asyncio

    from bernstein.core.server.dashboard_tokens import is_loopback_host
    from bernstein.core.server.server_middleware import LoopbackHostMiddleware

    assert is_loopback_host("LOCALHOST") is True
    assert is_loopback_host("[::1]") is True

    async def _raw_host_probe(scope_type: str, headers: list[tuple[bytes, bytes]]) -> list[dict[str, Any]]:
        sent: list[dict[str, Any]] = []

        async def _app(_s: Any, _r: Any, send: Any) -> None:
            await send({"type": "accepted"})

        async def _recv() -> dict[str, Any]:
            return {"type": "http.disconnect"}

        async def _send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        mw = LoopbackHostMiddleware(_app)
        await mw({"type": scope_type, "headers": headers}, _recv, _send)
        return sent

    dup_headers = [(b"host", b"127.0.0.1:8052"), (b"host", b"evil.example:8052")]
    assert asyncio.run(_raw_host_probe("http", dup_headers))[0]["status"] == 403
    assert asyncio.run(_raw_host_probe("http", []))[0]["status"] == 403
    assert asyncio.run(_raw_host_probe("websocket", dup_headers))[0] == {"type": "websocket.close", "code": 1008}


def test_serve_loopback_refuses_and_rotates_unsafe_token_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unsafe .sdd/runtime/auth.token (symlink, group/other bits, or foreign uid) is never reused and gets rotated."""
    from bernstein.core.run_auth_token import persist_run_auth_token, run_auth_token_path

    monkeypatch.delenv("BERNSTEIN_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("BERNSTEIN_DASHBOARD_PASSWORD", raising=False)
    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
    monkeypatch.chdir(tmp_path)

    # Case 1: symlink target must never be read or modified; link is rotated into a 0600 regular file.
    decoy = tmp_path / "decoy.txt"
    decoy.write_text("stale-unsafe-token", encoding="utf-8")
    token_path = run_auth_token_path(tmp_path)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.symlink_to(decoy)

    _capture_uvicorn_app(monkeypatch)
    res_sym = CliRunner().invoke(gui_cli.serve, ["--no-open", "--host", "127.0.0.1", "--port", "8052"])
    assert res_sym.exit_code == 0, res_sym.output
    minted_sym = os.environ.pop("BERNSTEIN_AUTH_TOKEN", "")
    assert minted_sym
    assert minted_sym != "stale-unsafe-token"
    assert not token_path.is_symlink()
    assert token_path.read_text(encoding="utf-8").strip() == minted_sym
    assert decoy.read_text(encoding="utf-8") == "stale-unsafe-token"

    if sys.platform != "win32":
        # Case 2: permissive mode (0644) must be refused and rotated back to 0600.
        persist_run_auth_token(tmp_path, "weak-mode-token")
        token_path.chmod(0o644)
        res_mode = CliRunner().invoke(gui_cli.serve, ["--no-open", "--host", "127.0.0.1", "--port", "8052"])
        assert res_mode.exit_code == 0, res_mode.output
        minted_mode = os.environ.pop("BERNSTEIN_AUTH_TOKEN", "")
        assert minted_mode
        assert minted_mode != "weak-mode-token"
        assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
        assert token_path.read_text(encoding="utf-8").strip() == minted_mode

        # Case 3: foreign owner uid must be refused and rotated cleanly.
        persist_run_auth_token(tmp_path, "foreign-owner-token")
        foreign_uid = token_path.stat().st_uid + 1
        # Only the run-token reader sees an owner mismatch. Other startup
        # checks, including signing-key custody, must see the real uid.
        from types import SimpleNamespace

        from bernstein.core import run_auth_token

        token_os = SimpleNamespace(**vars(os))
        token_os.getuid = lambda: foreign_uid
        monkeypatch.setattr(run_auth_token, "os", token_os)
        res_uid = CliRunner().invoke(gui_cli.serve, ["--no-open", "--host", "127.0.0.1", "--port", "8052"])
        assert res_uid.exit_code == 0, res_uid.output
        rotated = os.environ.pop("BERNSTEIN_AUTH_TOKEN", "")
        assert rotated
        assert rotated != "foreign-owner-token"
        assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
        assert token_path.read_text(encoding="utf-8").strip() == rotated


def test_loopback_host_403_names_allowed_hosts_and_allowlist_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """403 names BERNSTEIN_ALLOWED_HOSTS; allowlisted proxy/localhost variants pass while unknown hosts stay 403."""
    monkeypatch.delenv("BERNSTEIN_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("BERNSTEIN_DASHBOARD_PASSWORD", raising=False)
    monkeypatch.delenv("BERNSTEIN_ALLOWED_HOSTS", raising=False)
    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
    (tmp_path / ".sdd").mkdir()
    monkeypatch.chdir(tmp_path)

    apps = _capture_uvicorn_app(monkeypatch)
    res_default = CliRunner().invoke(gui_cli.serve, ["--no-open", "--host", "127.0.0.1", "--port", "8052"])
    assert res_default.exit_code == 0, res_default.output
    minted_default = os.environ.pop("BERNSTEIN_AUTH_TOKEN", "")
    assert minted_default

    with TestClient(apps[-1], base_url="http://127.0.0.1:8052") as c:
        for rejected_host in ("evil.example:8052", "localhost.:8052", "foo.localhost:8052"):
            resp = c.get("/ui/", headers={"Host": rejected_host})
            assert resp.status_code == 403, f"expected 403 for {rejected_host}, got {resp.status_code}"
            assert "BERNSTEIN_ALLOWED_HOSTS" in resp.json()["detail"]

    monkeypatch.setenv("BERNSTEIN_ALLOWED_HOSTS", "host.docker.internal, foo.localhost, localhost.")
    res_allowed = CliRunner().invoke(gui_cli.serve, ["--no-open", "--host", "127.0.0.1", "--port", "8052"])
    assert res_allowed.exit_code == 0, res_allowed.output
    minted_allowed = os.environ["BERNSTEIN_AUTH_TOKEN"]

    with TestClient(apps[-1], base_url="http://127.0.0.1:8052") as c:
        for allowed_host in ("host.docker.internal:8052", "foo.localhost:8052", "localhost.:8052"):
            assert c.get("/ui/", headers={"Host": allowed_host}).status_code == 200
            assert (
                c.get(
                    "/api/v1/tasks", headers={"Host": allowed_host, "Authorization": f"Bearer {minted_allowed}"}
                ).status_code
                == 200
            )
        with c.websocket_connect(
            "/ws",
            headers={"Host": "host.docker.internal:8052", "Authorization": f"Bearer {minted_allowed}"},
        ):
            pass

        still_rejected = c.get("/ui/", headers={"Host": "evil.example:8052"})
        assert still_rejected.status_code == 403
        assert "BERNSTEIN_ALLOWED_HOSTS" in still_rejected.json()["detail"]
        with pytest.raises(WebSocketDenialResponse) as ws_rejected:
            with c.websocket_connect(
                "/ws",
                headers={"Host": "evil.example:8052", "Authorization": f"Bearer {minted_allowed}"},
            ):
                pass
        assert ws_rejected.value.status_code == 403
