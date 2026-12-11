## Agent JWT signing keys and verification

On POSIX, agent JWT file signers require a regular, owner-only key file
owned by the process user. First startup publishes the complete key before
another process can load it. Agent identity verification requires the current
key ID, and JWT verification accepts canonical unpadded base64url. An offline
verifier can check the signature with the published JWK. Only the issuing
install can confirm revocation, suspension and the authenticated identity record.
