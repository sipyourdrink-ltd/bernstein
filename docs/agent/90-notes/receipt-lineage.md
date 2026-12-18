# Audit Receipts and Lineage

An audit receipt embeds a range of events. Its subject digest is the SHA-256
head of that range (`src/bernstein/core/security/audit_receipt.py:24`).

## Receipt Specifications

- **Formats.** Audit receipts support `cose`, `intoto` and `transparency`
  (`src/bernstein/core/security/audit_receipt.py:115`). The `intoto` format
  wraps an in-toto statement in a Dead Simple Signing Envelope (DSSE)
  (`src/bernstein/core/security/audit_receipt.py:10`).
- **Bundles.** `wrap_bundle` creates a DSSE envelope for an audit bundle
  and signs it with the supplied Ed25519 key
  (`src/bernstein/core/security/audit_dsse.py:354`).
- **Build result.** `AuditReceipt` records the event count, range head and
  canonical receipt bytes (`src/bernstein/core/security/audit_receipt.py:136`).
  `AuditReceiptError` is a base class for build errors
  (`src/bernstein/core/security/audit_receipt.py:122`). An unknown format
  raises `ValueError` (`src/bernstein/core/security/audit_receipt.py:677`).

## Offline verification

- `bernstein-verify-receipt verify` calls `run_verify`
  (`verify_cli/bernstein_verify_receipt/__main__.py:129`). By default, the
  key check fails without a pinned key
  (`verify_cli/bernstein_verify_receipt/verify.py:1088`). If you explicitly
  accept the embedded key alone, a pass confirms only internal consistency
  (`verify_cli/bernstein_verify_receipt/verify.py:1131`).
- The main package registers `verify-audit-receipt` (`pyproject.toml:351`).
  Its entry point runs `tools/verify_audit_receipt.py` in a subprocess
  (`src/bernstein/core/verifier/audit_receipt_verifier.py:60`).
