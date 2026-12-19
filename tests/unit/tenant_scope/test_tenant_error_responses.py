"""Public error responses when the authenticated request's tenant cannot be resolved."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from bernstein.core.security import tenant_gate
from bernstein.core.security.auth import AuthRole
from tests.unit.tenant_scope.conftest import TENANT_A, Fixture, _credential, _sso_credential

if TYPE_CHECKING:
    from httpx import AsyncClient

pytestmark = [pytest.mark.anyio, pytest.mark.ci, pytest.mark.auth_enabled]


@pytest.fixture(
    params=[
        pytest.param((PermissionError, 403, "Tenant access denied"), id="forbidden"),
        pytest.param((LookupError, 404, "Tenant not found"), id="missing"),
    ]
)
def resolver_failure(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> tuple[int, str]:
    error_type, status, detail = request.param
    resolver = Mock(side_effect=error_type("synthetic resolver diagnostic"))
    monkeypatch.setattr(tenant_gate, "resolve_request_effective_tenant", resolver)
    return status, detail


async def test_task_gate_error(fx: Fixture, client: AsyncClient, resolver_failure: tuple[int, str]) -> None:
    status, detail = resolver_failure
    response = await client.get(f"/tasks/{fx.task_a_id}", headers=_credential(fx, "sso_viewer").headers)

    assert response.status_code == status
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"detail": detail}


async def test_scim_list_error(fx: Fixture, client: AsyncClient, resolver_failure: tuple[int, str]) -> None:
    status, detail = resolver_failure
    admin = _sso_credential(fx.app, "scim-admin", AuthRole.ADMIN, TENANT_A)
    response = await client.get("/scim/v2/Users", headers=admin.headers)

    assert response.status_code == status
    assert response.headers["content-type"] == "application/scim+json"
    expected = {"schemas": ["urn:ietf:params:scim:api:messages:2.0:Error"], "status": str(status), "detail": detail}
    if status == 404:
        expected["scimType"] = "invalidValue"
    assert response.json() == expected
