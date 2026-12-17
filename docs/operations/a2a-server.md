# A2A JSON-RPC server surface

Bernstein's inbound adapter supports the **A2A 1.0 wire contract**, following
[specification v1.0.1](https://a2a-protocol.org/latest/specification/), at
`POST /a2a/v1`. The endpoint retains the previous initialization-free 0.3
JSON-RPC method shapes for existing callers. SDK versions and specification
patch releases are separate from the negotiated protocol version `1.0`.

The adapter is **off by default**. Set `BERNSTEIN_A2A_SERVER_ENABLED=1` and
configure at least one credential before publishing its discovery URL.

## Enable it

```bash
export BERNSTEIN_A2A_SERVER_ENABLED=1
export BERNSTEIN_A2A_API_KEYS="partner-a=<key-a>,partner-b=<key-b>"
export BERNSTEIN_A2A_OAUTH_CLIENTS="app-x=<secret-x>"
export BERNSTEIN_A2A_OAUTH_SIGNING_SECRET="<random-secret>"
export BERNSTEIN_PUBLIC_BASE_URL="https://node.example"
```

API keys and OAuth clients are alternatives; configure whichever the deployment
uses. JSON-RPC runs its existing credential checks and authentication backoff,
independently of the server's general bearer middleware. Missing or invalid
credentials receive HTTP 401 with a `WWW-Authenticate` challenge. Production
interfaces must use HTTPS.

## Discovery and offline verification

`GET /.well-known/agent-card.json` returns the standard A2A AgentCard when the
adapter is enabled, or 404 when disabled. Its `supportedInterfaces` entries are
objects containing `url`, `protocolBinding: "JSONRPC"`, and
`protocolVersion: "1.0"`. Named tenant interfaces also carry `tenant`; send that
value in the request parameters. Tenant selection remains constrained by the
authenticated request's existing tenant permissions.

The card declares only configured authentication schemes, using the A2A 1.0
`securitySchemes` map and `securityRequirements`. Its `capabilities` object
explicitly disables modern streaming, push notifications, and extended cards.
Those operations return the specified unsupported-capability errors. Task
creation, polling, listing, and cancellation are implemented.

`signatures[]` uses the standard `protected` and `signature` fields. Strip the
array, JCS-canonicalize the body, and verify its Ed25519 JWS against the key with
the matching protected `kid` at `/.well-known/agent.json/keys`. The optional
`urn:bernstein:capability-card:v1` extension carries the independently signed
Bernstein delegation policy in `capabilities.extensions[].params.capabilityCard`.
It can also be verified with `verify_capability_card()`.

`/.well-known/agent.json` remains the separately signed **Bernstein service
manifest** for existing consumers. It retains the custom endpoints and capability
card, identifies its format as `bernstein-service/1.0`, and links to standard
A2A discovery when enabled. Its generic `/tasks` REST API is not advertised as
an A2A HTTP+JSON binding. The two documents have different schemas and signatures.

`bernstein interop a2a conformance --agent-card card.json --jwks keys.json`
verifies Bernstein's Ed25519 signed-card profile over the original canonical
body. The report identifies standard cards as `a2a-agent-card-v1` and retained
service manifests as `bernstein-service-card-v1`; archived signatures remain
verifiable without relabeling their old wire format as standard A2A. This
offline trust check does not certify every optional A2A operation or JWS algorithm.

## Authentication

Send `X-API-Key: <key>` or exchange OAuth client credentials:

```bash
curl -s -X POST https://node.example/a2a/v1/oauth/token \
  -d grant_type=client_credentials \
  -d client_id=app-x -d client_secret=<secret-x>
```

Then send `Authorization: Bearer <access_token>`. Tokens are stateless and
restart-safe when the configured signing secret is stable. Failed token requests
use OAuth error responses. Modern task access is scoped to the authenticated
caller and authorized tenant; listing, reading, and cancellation enforce the same
scope and do not reveal tasks outside it.

## Calling A2A 1.0

Use `Content-Type: application/json` and `A2A-Version: 1.0` on every request.
The version can also be supplied as `?A2A-Version=1.0`. Missing or empty versions
select legacy 0.3 behavior. Unsupported versions return `-32009`. Specification
patch components do not affect negotiation.

`SendMessage` accepts ProtoJSON messages, with enum names and untagged content:

```json
{"jsonrpc":"2.0","id":1,"method":"SendMessage",
 "params":{"message":{"role":"ROLE_USER","parts":[{"text":"review the auth module"}],"messageId":"m1"},
           "configuration":{"returnImmediately":true}}}
```

ProtoJSON enum numbers are also accepted (`role: 1` is `ROLE_USER`), as are
integral numeric forms for int32 fields such as `pageSize: "1e2"`. Responses
use enum names. Boolean, fractional, and out-of-range values are rejected
before a task is created.

The result is `{"task": {...}}`. The task contains a stable `id`, `contextId`,
and a status such as `TASK_STATE_SUBMITTED`. Supplying `message.contextId`
associates a new task with that context. Additional messages targeting an existing
`message.taskId` are not implemented and return `-32004` after access checking;
this never creates a replacement task. Only text/plain input is supported.

**Blocking is the default.** Omitting `configuration.returnImmediately`, or
setting it to false, waits for terminal or interrupted task state. After 60
seconds the request returns a timeout error containing `taskId` in the typed
error details; the task continues normally and remains available through
`GetTask`. A queued task is never reported as completed.

`GetTask` returns the current Task directly:

```json
{"jsonrpc":"2.0","id":2,"method":"GetTask","params":{"id":"<taskId>","historyLength":0}}
```

A completed task includes an artifact with a `{"text":"..."}` part and a
`{"data":{"attested":{...},"lineageReceipt":{...}}}` part. The receipt covers
the same exact payload used by legacy clients. Completion receipts are reused on
later polls. No receipt is claimed when the node cannot issue one.

`ListTasks` accepts `contextId`, `status`, `statusTimestampAfter`, `pageSize`
(1–100, default 50), `pageToken`, `historyLength`, and `includeArtifacts`.
It returns only caller-visible tasks, sorted by status timestamp descending,
with cursor-based pagination. `nextPageToken` is always present and is an empty
string at the end. Artifacts are omitted unless `includeArtifacts` is true.
Cursors are tied to the caller, tenant, and filters; keep those filters unchanged
for subsequent pages.

`CancelTask`, with `params.id`, uses Bernstein's existing cancellation lifecycle
and receipt path. Already canceled tasks return their existing state. Tasks that
cannot be canceled return `-32002`; unavailable tasks return `-32001`.

| A2A 1.0 state | Bernstein status |
|---|---|
| `TASK_STATE_SUBMITTED` | `open`, `planned` |
| `TASK_STATE_WORKING` | `claimed`, `in_progress`, `waiting_for_subtasks` |
| `TASK_STATE_INPUT_REQUIRED` | `blocked`, `blocked_by_abandon`, `pending_approval`, `suspended` |
| `TASK_STATE_COMPLETED` | `done`, `closed` |
| `TASK_STATE_FAILED` | `failed`, `refused`, `abandoned`, `orphaned` |
| `TASK_STATE_CANCELED` | `cancelled` |

## Existing 0.3 callers

With no version header, `message/send`, `tasks/get`, and `message/stream` keep
their previous request and response shapes: lowercase role/state names, `kind`
discriminators, and an unwrapped task result. The legacy SSE method supplies an
acceptance and a status snapshot; terminal results remain available by polling.
This legacy behavior is not advertised as A2A 1.0 streaming support.

## Verify an answer offline

Extract `parts[].data.attested` and `parts[].data.lineageReceipt`, then run:

```bash
bernstein a2a verify --receipt receipt.json --response attested.json
```

Verification checks the content hash and signature. Use `--trusted-jwk` to pin
the operator's published signing key. A missing receipt is an unverifiable result;
a changed payload fails verification.

## Publish for discovery

`bernstein a2a publish --endpoint https://node.example/a2a` projects the node's
signed capability card into local Bernstein proof records. Each carries a
verifiable publisher fingerprint for peers that consume this private format.
The command writes files and does not register the node with an external service.

Three surfaces are supported; pass `--surface` (repeatable) to select:

| Surface | Record shape | Trust root |
| --- | --- | --- |
| `a2a-card` | A Bernstein proof wrapper carrying its signed capability card (JWS per RFC 7515 over RFC 8785 bytes), distinct from the standard A2A AgentCard. | The card's own Ed25519 key. |
| `mcp-registry` | A historical Bernstein proof wrapper carrying the `ed25519/<fp>` publisher block its MCP verifier parses. This is not an official MCP Registry `server.json`. | The card's own Ed25519 key. |
| `agntcy-ads` | An OASF capability descriptor with Sigstore provenance. | A distinct provenance key (Sigstore, or a local Ed25519 fallback). |

For the official MCP Registry, Bernstein's release workflow submits the separate
[root `server.json`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/server.json).
That package listing uses the released `2025-12-11` registry schema and is tested
against its complete pinned schema. Its namespace authentication and package
ownership checks are independent of these local proof wrappers. The historical
surface names remain unchanged so saved records keep working.

The default publish emits `a2a-card` and `mcp-registry`. The AGNTCY ADS surface
is opt-in — it signs its OASF descriptor with a provenance key distinct from the
card key — so request it explicitly:

```bash
bernstein a2a publish --endpoint https://node.example/a2a --surface agntcy-ads
```

The OASF descriptor is a deterministic projection of the signed card, pinned to
a stated OASF schema version: `advertised_tools` map onto OASF skills and the
card's policy block (cost cap, redaction tier, sandbox profile) maps onto a
`bernstein.policy` extension. The record carries a Sigstore provenance
attestation over the descriptor; when the `sigstore` package or network is
unavailable it falls back to a local Ed25519 signature, recorded as the
provenance `trust_root`. `verify_publication_record()` verifies an ADS record
offline — it rebuilds the descriptor from the embedded card, rejects any byte
that does not match the deterministic projection, and checks the provenance
signature — so a tampered descriptor is rejected without contacting the node.
The provenance key is minted once and reused (persisted beside the card), so
republishing an unchanged node rewrites byte-identical descriptor bytes.

Cards expire after 24 hours. `publish` re-issues an expired card from its own
claims (issuer, tools, policies) on the key persisted beside the card, so both
the fingerprint and the claims survive each validity window. Re-issue re-signs
only what the stored signature already bound: a card whose body was edited
after signing is refused rather than re-signed. The key file must match the
card: if it is missing or belongs to a different card, publish refuses rather
than minting a new identity — restore the key the card was issued with, or
mint a new card with `bernstein interop a2a card` and re-trust the new
fingerprint. A card is re-issued only once it is past its `expires_at`, so a
publish shortly before expiry sends the card as-is and the next run after
expiry re-issues it; schedule republication with that in mind.

## Related

- [Signed A2A message receipts](a2a-message-receipts.md)
- [A2A interop (peer cards)](../interop/a2a.md)
- [A2A architecture](../architecture/a2a.md)
