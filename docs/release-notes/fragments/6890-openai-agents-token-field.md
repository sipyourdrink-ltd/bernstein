## Correct OpenAI Agents request defaults

The OpenAI Agents adapter no longer sends the routing budget as an implicit
output limit. It omits mode-profile sampling defaults for all models, custom
aliases, and council requests, while preserving explicit settings on custom
endpoints. Explicit `top_k` is sent in the SDK's extra request body so the
endpoint can validate it.
For single-model runs, GPT-5 mini completion limits use
`max_completion_tokens` on custom Chat Completions endpoints. Council
candidates and judges retain `max_tokens`, including GPT-5 mini members.
The standard Responses route and other models retain their existing token
fields. Explicit invalid custom-endpoint settings are still
provider-validated (#6890).
