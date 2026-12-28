# Governance Layer Architecture

Bernstein is an open-source governance layer for AI agents
(`pyproject.toml:8`).

## Core Architectural Invariants

- **Scheduling.** `Orchestrator` groups tasks into batches and delegates
  agent launches to the spawner. The scheduler makes these decisions
  deterministically without calling a model
  (`src/bernstein/core/orchestration/orchestrator.py:417`).
- **Workspace selection.** For a nonempty batch, `needs_git_worktree` checks
  whether any task produces a `code_diff`
  (`src/bernstein/core/tasks/artifact_completion.py:181`). Artifact-only
  sessions can use a plain directory
  (`src/bernstein/core/agents/spawner_worktree.py:36`).
  See [adapter isolation](adapter-isolation.md) for the limits of a worktree.
- **Audit trail.** `AuditChainStore` exposes the head of the HMAC chain that
  `AuditLog` maintains (`src/bernstein/core/security/audit_chain.py:1174`).
  `build_receipt` takes a signer and a time range to produce an
  [offline-verifiable receipt](receipt-lineage.md)
  (`src/bernstein/core/security/audit_receipt.py:629`).
- **Policy.** The orchestrator uses `approval` and `merge_strategy` to decide
  whether to create an approval gate
  (`src/bernstein/core/orchestration/orchestrator.py:884`).
  It separately evaluates the cost policy before dispatching batches
  (`src/bernstein/core/orchestration/orchestrator.py:2110`).
