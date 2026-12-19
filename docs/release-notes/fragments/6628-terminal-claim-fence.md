## Task reports can identify their original claim

Send the claim's `claim_token` with a completion or failure to prevent a
delayed report from changing another execution's result. The server returns
HTTP 409 for a superseded claim. Clients that omit the token retain their
existing behavior (#6628).
