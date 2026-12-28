"""A2A 1.0 wire vectors from the normative v1.0.1 proto and JSON-RPC binding.

https://github.com/a2aproject/A2A/blob/v1.0.1/specification/a2a.proto
These exercise independent JSON requests through ASGI, including the legacy path.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from bernstein.core.protocols.a2a.receipt import A2ATaskReceipt, verify_task_receipt
from bernstein.core.security.agent_card_signer import canonicalize_jcs, ed25519_pem_from_jwk
from bernstein.core.server import create_app


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture()
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("BERNSTEIN_AUTH_DISABLED", "1")
    monkeypatch.setenv("BERNSTEIN_A2A_SERVER_ENABLED", "1")
    monkeypatch.setenv("BERNSTEIN_A2A_API_KEYS", "alice=key-alice,bob=key-bob")
    monkeypatch.setenv("BERNSTEIN_A2A_OAUTH_CLIENTS", "client-x=secret-x")
    monkeypatch.setenv("BERNSTEIN_A2A_OAUTH_SIGNING_SECRET", "test-only-signing-secret")
    monkeypatch.setenv("BERNSTEIN_AGENT_CARD_KEY_DIR", str(tmp_path / "keys"))
    from bernstein.core.routes import well_known

    well_known._reset_signing_keypair_for_tests(tmp_path / "keys")
    return create_app(jsonl_path=tmp_path / ".sdd" / "runtime" / "tasks.jsonl")


@pytest.fixture()
async def client(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


def send_params(*, immediate: bool = True, context: str = "") -> dict[str, Any]:
    message = {"messageId": "message-1", "role": "ROLE_USER", "parts": [{"text": "Review the fixture"}]}
    if context:
        message["contextId"] = context
    return {"message": message, "configuration": {"returnImmediately": immediate}}


async def call(client, method, params=None, *, version="1.0", caller="alice"):
    return await client.post(
        "/a2a/v1",
        headers={"X-API-Key": f"key-{caller}", "A2A-Version": version},
        json={"jsonrpc": "2.0", "id": "request-1", "method": method, "params": params or {}},
    )


async def complete(app, task_id: str) -> None:
    linked = app.state.a2a_handler.get_task(task_id).bernstein_task_id
    await app.state.store.claim_by_id(linked)
    await app.state.store.complete(linked, "fixture completed")


@pytest.mark.anyio
async def test_standard_card_shapes_and_signature_verify_independently(client):
    response = await client.get("/.well-known/agent-card.json")
    assert response.status_code == 200
    card = response.json()
    assert card["supportedInterfaces"][0] == {
        "url": "http://127.0.0.1:8052/a2a/v1",
        "protocolBinding": "JSONRPC",
        "protocolVersion": "1.0",
    }
    assert card["defaultInputModes"] == ["text/plain"]
    assert card["capabilities"]["streaming"] is False
    assert card["capabilities"]["pushNotifications"] is False
    assert card["capabilities"]["extendedAgentCard"] is False
    assert set(card["securitySchemes"]["a2a-api-key"]) == {"apiKeySecurityScheme"}
    assert card["securityRequirements"] == [
        {"schemes": {"a2a-api-key": {"list": []}}},
        {"schemes": {"a2a-oauth2": {"list": []}}},
    ]
    assert not ({"protocolVersion", "url", "authentication", "capabilityCard", "additionalInterfaces"} & card.keys())
    signature = card.pop("signatures")[0]
    assert set(signature) == {"protected", "signature"}
    protected = json.loads(base64.urlsafe_b64decode(signature["protected"] + "=="))
    keys = (await client.get("/.well-known/agent.json/keys")).json()["keys"]
    key = next(key for key in keys if key["kid"] == protected["kid"])
    from cryptography.hazmat.primitives.serialization import load_pem_public_key

    public_key = load_pem_public_key(ed25519_pem_from_jwk(key))
    signed = signature["protected"] + "." + base64.urlsafe_b64encode(canonicalize_jcs(card)).rstrip(b"=").decode()
    public_key.verify(base64.urlsafe_b64decode(signature["signature"] + "=="), signed.encode())
    assert "etag" in response.headers


@pytest.mark.anyio
async def test_send_get_completion_preserve_receipt_in_protojson(client, app):
    sent = (await call(client, "SendMessage", send_params(context="conversation-1"))).json()["result"]
    assert set(sent) == {"task"}
    task = sent["task"]
    assert "kind" not in task
    assert task["contextId"] == "conversation-1"
    assert task["status"]["state"] == "TASK_STATE_SUBMITTED"
    assert task["status"]["timestamp"].endswith("Z")
    await complete(app, task["id"])
    done = (await call(client, "GetTask", {"id": task["id"], "historyLength": 0})).json()["result"]
    assert done["status"]["state"] == "TASK_STATE_COMPLETED"
    assert done["status"]["timestamp"].endswith("Z")
    assert "history" not in done
    parts = done["artifacts"][0]["parts"]
    assert parts[0] == {"text": "fixture completed"}
    assert "kind" not in parts[1]
    data = parts[1]["data"]
    assert verify_task_receipt(A2ATaskReceipt.from_dict(data["lineageReceipt"]), response=data["attested"]).ok


@pytest.mark.anyio
async def test_default_send_waits_for_a_terminal_state(client, app):
    pending = asyncio.create_task(call(client, "SendMessage", {"message": send_params()["message"]}))
    for _ in range(100):
        tasks = app.state.a2a_handler.list_tasks()
        if tasks and tasks[0].bernstein_task_id and app.state.store.get_task(tasks[0].bernstein_task_id):
            break
        await asyncio.sleep(0.01)
    assert tasks and not pending.done()
    await complete(app, tasks[0].id)
    response = await asyncio.wait_for(pending, timeout=3)
    assert response.json()["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"


@pytest.mark.anyio
async def test_blocking_timeout_is_an_error_and_keeps_the_task_pollable(client, monkeypatch):
    from bernstein.core.routes import a2a_jsonrpc

    monkeypatch.setattr(a2a_jsonrpc, "_V1_WAIT_SECONDS", 0)
    response = (await call(client, "SendMessage", send_params(immediate=False))).json()
    assert response["error"]["code"] == -32000
    task_id = response["error"]["data"][0]["metadata"]["taskId"]
    assert (await call(client, "GetTask", {"id": task_id})).json()["result"]["status"][
        "state"
    ] == "TASK_STATE_SUBMITTED"


@pytest.mark.anyio
async def test_list_cursor_filters_scope_and_stable_timestamps(client):
    ids = []
    for _ in range(3):
        ids.append((await call(client, "SendMessage", send_params(context="c1"))).json()["result"]["task"]["id"])
    first = (await call(client, "ListTasks", {"pageSize": 1, "contextId": "c1"})).json()["result"]
    assert first["totalSize"] == 3 and first["pageSize"] == 1 and first["nextPageToken"]
    assert first["tasks"][0]["id"] == ids[-1]
    assert all(task["status"]["timestamp"].endswith("Z") for task in first["tasks"])
    assert "artifacts" not in first["tasks"][0]
    second = (
        await call(
            client,
            "ListTasks",
            {
                "pageSize": 2,
                "contextId": "c1",
                "pageToken": first["nextPageToken"],
                "includeArtifacts": True,
            },
        )
    ).json()["result"]
    assert [task["id"] for task in second["tasks"]] == list(reversed(ids[:-1]))
    assert second["nextPageToken"] == "" and second["totalSize"] == 3
    assert all("artifacts" in task for task in second["tasks"])
    again = (await call(client, "GetTask", {"id": ids[-1]})).json()["result"]
    assert again["status"]["timestamp"] == first["tasks"][0]["status"]["timestamp"]
    mismatch = (await call(client, "ListTasks", {"contextId": "other", "pageToken": first["nextPageToken"]})).json()
    assert mismatch["error"]["code"] == -32602
    empty = (await call(client, "ListTasks", {"status": "TASK_STATE_COMPLETED"})).json()["result"]
    assert empty["tasks"] == [] and empty["nextPageToken"] == ""


@pytest.mark.anyio
async def test_modern_tasks_are_scoped_to_the_authenticated_caller(client):
    task_id = (await call(client, "SendMessage", send_params())).json()["result"]["task"]["id"]
    for method in ("GetTask", "CancelTask"):
        denied = (await call(client, method, {"id": task_id}, caller="bob")).json()
        assert denied["error"]["code"] == -32001
    assert (await call(client, "ListTasks", caller="bob")).json()["result"]["tasks"] == []
    denied = (await call(client, "GetTask", {"id": task_id, "tenant": "other-tenant"})).json()
    assert denied["error"]["code"] == -32001


@pytest.mark.anyio
async def test_cancel_uses_store_lifecycle_and_is_idempotent(client, app):
    task_id = (await call(client, "SendMessage", send_params())).json()["result"]["task"]["id"]
    canceled = (await call(client, "CancelTask", {"id": task_id})).json()["result"]
    assert canceled["status"]["state"] == "TASK_STATE_CANCELED"
    assert (await call(client, "CancelTask", {"id": task_id})).json()["result"] == canceled
    linked = app.state.a2a_handler.get_task(task_id).bernstein_task_id
    assert app.state.store.get_task(linked).status.value == "cancelled"
    done_id = (await call(client, "SendMessage", send_params())).json()["result"]["task"]["id"]
    await complete(app, done_id)
    assert (await call(client, "CancelTask", {"id": done_id})).json()["error"]["code"] == -32002


@pytest.mark.anyio
async def test_optional_capabilities_return_protocol_errors_without_creating_work(client, app):
    for method, expected in (
        ("SendStreamingMessage", -32004),
        ("SubscribeToTask", -32004),
        ("GetExtendedAgentCard", -32004),
        ("CreateTaskPushNotificationConfig", -32003),
        ("GetTaskPushNotificationConfig", -32003),
        ("ListTaskPushNotificationConfigs", -32003),
        ("DeleteTaskPushNotificationConfig", -32003),
    ):
        assert (await call(client, method)).json()["error"]["code"] == expected
    assert app.state.a2a_handler.list_tasks() == []


@pytest.mark.anyio
async def test_versions_are_explicit_and_legacy_methods_remain_available(client, app):
    assert (await call(client, "SendMessage", send_params(), version="2.0")).json()["error"]["code"] == -32009
    assert not app.state.a2a_handler.list_tasks()
    assert (await call(client, "message/send", send_params())).json()["error"]["code"] == -32601
    legacy_params = {"message": {"parts": [{"kind": "text", "text": "Legacy task"}]}}
    legacy = (await call(client, "message/send", legacy_params, version="")).json()["result"]
    assert legacy["kind"] == "task" and legacy["status"]["state"] == "submitted"
    assert (await call(client, "ListTasks", version="1.0.1")).status_code == 200
    query = await client.post(
        "/a2a/v1?A2A-Version=1.0",
        headers={"X-API-Key": "key-alice"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "ListTasks",
            "params": {},
        },
    )
    assert "tasks" in query.json()["result"]


@pytest.mark.anyio
async def test_invalid_inputs_fail_before_creating_work(client, app):
    for field, value, code in (
        ("messageId", "", -32602),
        ("role", "user", -32602),
        ("parts", [{"kind": "text", "text": "old shape"}], -32602),
        ("parts", [{"url": "https://example.com/file"}], -32005),
    ):
        params = copy.deepcopy(send_params())
        params["message"][field] = value
        assert (await call(client, "SendMessage", params)).json()["error"]["code"] == code
    for field, value in (("returnImmediately", "true"), ("historyLength", -1)):
        params = send_params()
        params["configuration"][field] = value
        assert (await call(client, "SendMessage", params)).json()["error"]["code"] == -32602
    assert (await call(client, "ListTasks", {"pageSize": 0})).json()["error"]["code"] == -32602
    assert (await call(client, "ListTasks", {"pageToken": "invalid"})).json()["error"]["code"] == -32602
    assert not app.state.a2a_handler.list_tasks()


@pytest.mark.anyio
async def test_unsupported_followup_never_creates_an_unrelated_task(client, app):
    task_id = (await call(client, "SendMessage", send_params())).json()["result"]["task"]["id"]
    params = send_params()
    params["message"]["taskId"] = task_id
    assert (await call(client, "SendMessage", params)).json()["error"]["code"] == -32004
    assert len(app.state.a2a_handler.list_tasks()) == 1


@pytest.mark.anyio
async def test_protojson_optional_null_fields_and_integer_strings(client):
    params = send_params()
    params.update(metadata=None, tenant=None)
    params["message"].update(metadata=None, taskId=None)
    params["message"]["parts"][0]["mediaType"] = None
    params["configuration"].update(historyLength="0", acceptedOutputModes=None)
    task = (await call(client, "SendMessage", params)).json()["result"]["task"]
    assert "history" not in task
    listed = (await call(client, "ListTasks", {"pageSize": "1", "includeArtifacts": None})).json()["result"]
    assert listed["pageSize"] == 1 and len(listed["tasks"]) == 1


@pytest.mark.anyio
async def test_modern_transport_requires_json_content_type(client, app):
    response = await client.post(
        "/a2a/v1",
        headers={"X-API-Key": "key-alice", "A2A-Version": "1.0", "Content-Type": "text/plain"},
        content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": send_params()}),
    )
    assert response.status_code == 415
    assert response.json()["id"] == 1
    assert not app.state.a2a_handler.list_tasks()


@pytest.mark.anyio
@pytest.mark.parametrize("role", [1, 2])
async def test_protojson_numeric_enums_and_int32_exponents(client, role):
    params = send_params()
    params["message"]["role"] = role
    params["configuration"]["historyLength"] = "0e0"
    task = (await call(client, "SendMessage", params)).json()["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_SUBMITTED"
    listed = (await call(client, "ListTasks", {"status": 1, "pageSize": "1e2", "historyLength": 1e0})).json()["result"]
    assert listed["pageSize"] == 100
    assert [row["id"] for row in listed["tasks"]] == [task["id"]]
    assert (await call(client, "ListTasks", {"status": 3})).json()["result"]["tasks"] == []


@pytest.mark.anyio
async def test_protojson_numeric_normalization_rejects_booleans_fractions_and_int32_overflow(client, app):
    for value in (True, "0.5", "2147483648", "1e100", "1e-100"):
        params = send_params()
        params["configuration"]["historyLength"] = value
        assert (await call(client, "SendMessage", params)).json()["error"]["code"] == -32602
    params = send_params()
    params["message"]["role"] = True
    assert (await call(client, "SendMessage", params)).json()["error"]["code"] == -32602
    assert (await call(client, "ListTasks", {"status": True})).json()["error"]["code"] == -32602
    assert not app.state.a2a_handler.list_tasks()
