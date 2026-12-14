## External policy audit records bind the AuthZEN request

`external_policy.decision` events from the policy hook registry now carry
`authzen_request_digest`. Operators holding the registry's AuthZEN request
can compare `AuthZenRequest.from_payload(payload).digest()` (`sha256:<hex>`)
with the audit record.
