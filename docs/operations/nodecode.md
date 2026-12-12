# Nodecode (optional OpenAI-compatible endpoint)

Operators can use [Nodecode's OpenAI-compatible API](https://nodecode.ai/docs/cyber)
through Bernstein's existing `openai_agents` adapter. Its base URL is
`https://api.nodecode.ai/v1`, with chat model ID `nodecode-cyber-v1`. This is
an opt-in configuration example, not a claim that a live Nodecode endpoint or
model has been certified by Bernstein.

## Configure the adapter

Install the optional SDK dependency with `pip install 'bernstein[openai]'`
(see the [adapter guide](../adapters/openai-agents.md)). Supply your Nodecode
API key (prefixed `sk-nc-`) as `NODECODE_API_KEY` in the host environment
using your secret manager. Keep the value out of YAML, command arguments and
receipts.

`NODECODE_API_KEY` is outside Bernstein's built-in credential-name allowlist.
Explicitly allow that name on the host:

```bash
export BERNSTEIN_ALLOWED_API_KEY_ENVS="${BERNSTEIN_ALLOWED_API_KEY_ENVS:+${BERNSTEIN_ALLOWED_API_KEY_ENVS},}NODECODE_API_KEY"
```

This preserves any credential names already allowed by the operator. If
credential scoping is enabled, also permit `NODECODE_API_KEY` for the intended
role in `.sdd/config/credential_scopes.yaml`, following the
[adapter credential guide](../adapters/openai-agents.md#credentials).

Copy [the example bernstein.yaml](https://github.com/sipyourdrink-ltd/bernstein/blob/main/examples/nodecode/bernstein.yaml)
into your project or merge its endpoint and `backend` role entries into your
existing configuration. Despite its name, `local_endpoints` accepts an
OpenAI-compatible hosted URL. The role inherits the profile's `base_url`,
`model` and `api_key_env`; do not repeat those fields alongside `endpoint:`.
The example supplies the environment variable's **name**, never the secret.
Other roles keep their existing adapter selection.

Choose an explicit chat model such as `nodecode-cyber-v1` from the
[Nodecode Cyber v1 documentation](https://nodecode.ai/docs/cyber). Keep the
same model ID in the profile, certification command and fallback chain.
Non-chat endpoints (such as image generation models) are outside this adapter
example.

## Qualify before dispatch

Run certification from the project root, where the configuration will be
loaded. This contacts the provider and may incur usage charges:

```bash
bernstein endpoints certify --base-url https://api.nodecode.ai/v1 --model nodecode-cyber-v1 --engine nodecode --api-key-env NODECODE_API_KEY --role backend
```

The equivalent doctor command uses these option names:

```bash
bernstein doctor --endpoint https://api.nodecode.ai/v1 --endpoint-model nodecode-cyber-v1 --endpoint-engine nodecode --endpoint-api-key-env NODECODE_API_KEY --role backend
```

Both commands run the existing reachability, chat completion, tool calling,
patch fidelity, timeout and context-floor probes. Require exit code 0 and a
passing verdict for every intended role before dispatch, and before adding an
entry to a `provider_availability` chain. This example does not configure
such a chain, so no binary availability probe is used for its adapter. Repeat
`--role` for additional roles; omitting it evaluates only the default
low-stakes tier.

The signed receipt is stored under
`.sdd/endpoints/certifications/<fingerprint>.json`, bound to the exact
`(base_url, model)` pair, anchored in the certification lineage spine and
mirrored in the audit chain. Verify the stored receipt offline:

```bash
bernstein endpoints verify --base-url https://api.nodecode.ai/v1 --model nodecode-cyber-v1
```

The example's `backend` role is gated: validating the configuration through
`load_and_validate` without a valid receipt certifying that role fails closed.
Low-stakes roles do not have the same automatic gate; operators must still
qualify them before adding their entries to a chain. Re-certify when changing
URL/model or when provider behavior changes. See
[endpoint profiles and certification](../reference/local-endpoints.md) for the
role tiers and receipt contract.

## Routing boundaries

This example selects `openai_agents` for `backend` through `role_model_policy`
and does not declare a Bernstein `provider_availability` chain. The adapter
uses the role's endpoint profile for its URL and key. If you add a chain,
qualify each model first; Bernstein then selects from the declared order and
recorded probe outcomes, with routing receipts, replay and offline verification
using the existing implementation.

Endpoint certification records observed behavior at qualification time.
Provider-side billing, API keys and usage tracking remain managed by the
operator in Nodecode; this configuration adds no billing or commercial
integration.
