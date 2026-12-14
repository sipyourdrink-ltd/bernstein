---
title: Bernstein - an open-source governance layer for AI agents
description: >-
  An open-source governance layer for AI agents. No model in the coordination
  loop, so replaying a plan reproduces its task graph byte-identically.
  Signed lineage plus an opt-in HMAC audit chain a reviewer checks offline,
  without rerunning it. Run Claude Code, Codex, Gemini CLI and others behind
  one governance surface, for any deliverable, with zero vendor lock-in.
tags:
  - orchestration
  - multi-agent
  - AI governance
  - AI coding agents
search:
  boost: 2
hide:
  - toc
---

<div class="bn-hero bn-illustrated" markdown>

<p class="bn-eyebrow">Bernstein documentation</p>

# Reproducible multi-agent runs. *Verifiable* results.

<p class="bn-lede">Any agent, any deliverable. A deterministic scheduler runs AI agents in parallel, gates what they produce, and records every step, so a run can be checked after the fact, offline, from its artifacts alone.</p>

<div class="bn-actions" markdown>
[Install](getting-started/install.md){ .md-button .md-button--primary }
[Take the first run](getting-started/first-run.md){ .md-button }
[Read the architecture](architecture/ARCHITECTURE.md){ .md-button }
</div>

<figure class="syd-illustration syd-illustration--section" markdown>
  ![A spectacled owl perches on an open book in a library.](assets/illustrations/owl.svg){ width="1448" height="1086" decoding=async }
</figure>

</div>

<figure markdown>
  ![A real bernstein demo run - mock agents fix four seeded bugs, ending on the run's signed receipt verifying offline](assets/demo-run/demo.gif){ loading=lazy width="820" }
  <figcaption>A real recorded run - its signed receipt and public key ship next to this recording, and CI re-verifies them on every push</figcaption>
</figure>

## What it does

Bernstein is an open-source governance layer for AI agents: it applies declared controls and records verifiable results. Its deterministic orchestration takes a goal, breaks it into tasks, assigns them to AI agents running in parallel, verifies the output, and merges code changes when the gates allow. You come back to working code, passing tests, and a clean git history - or, when a task declares an artifact contract, to a signed deliverable: a research dossier, a dataset, an audit evidence pack.

No framework to learn. No vendor lock-in. Supported agent integrations are replaceable through registered adapters, subject to task capabilities and role requirements; see the [adapter catalog](adapters/ADAPTER_GUIDE.md). The orchestrator itself is deterministic Python code. Zero LLM tokens on scheduling.

Results stay checkable after the run ends: an always-on lineage spine and replay journal record what happened, and an opt-in HMAC-chained audit log (`BERNSTEIN_AUDIT=1`) adds receipts you can verify offline.

What "offline" means, precisely. `bernstein artifact verify` and `bernstein audit verify --merkle-only` need only the on-disk artefacts: the Ed25519 signature on every lineage entry, the parent-hash chain, the re-derived content hash, and the Merkle seal over the daily audit files all check without any secret. Replaying the per-line HMAC chain is different: `bernstein audit verify`, `--hmac-only`, `audit verify-hmac` and `audit verify --receipt` all need the install's audit key, which by design lives outside the audit volume. To hand a reviewer who does not hold that key something they can still authenticate, export a pack with `bernstein audit export --signature-kind hmac-chain+pubkey`; it signs the chain head with the lineage Ed25519 key, so the bundle verifies against a public key alone.

## Install

With Python 3.12+ and Git, start with `uv` for an isolated install.
Choose one method below or see the [install guide](getting-started/install.md) for setup and platform options.

=== "uv"

    ```bash
    uv tool install bernstein
    ```

=== "pip"

    ```bash
    pip install bernstein
    ```

=== "pipx"

    ```bash
    pipx install bernstein
    ```

=== "brew"

    ```bash
    brew tap chernistry/tap
    brew install bernstein
    ```

Check the installed version and try the local demo. It uses mock agents
in a temporary Flask project and needs no provider account or API key.

```bash
bernstein --version
bernstein demo
```

Look for a version number and **Bugs fixed** showing **4 / 4**.
See [demo limits and receipt verification](getting-started/first-run.md#try-the-demo-first-no-api-key-needed).
For your own repository, [set up a worker and a working branch](getting-started/first-run.md)
before running a goal.

To watch an existing run in a browser, open that task server's `/ui/`
address when bundled UI assets are available (for example,
`http://127.0.0.1:8052/ui/` on the default task-server port).
`bernstein gui serve` starts a separate GUI server using its current
workspace; launching it in another directory selects that other workspace.
Use the running task server's UI address to watch its live run.

| ![A three-column terminal dashboard: agents with their live logs on the left, the task board on the right, an activity feed and a cost line underneath](assets/tui-agents.png) | ![Browser Tasks page with the Diff drawer showing working-tree changes](assets/webui-agents-diffs.png) |
|:---:|:---:|
| `bernstein live` — the terminal dashboard | `bernstein gui serve` — browser dashboard for its selected workspace |

## Why Bernstein?

<div class="grid cards" markdown>

- :material-speedometer:{ .lg .middle } **Deterministic scheduling**

    ---

    Pure Python orchestration - zero LLM tokens on coordination.
    Every decision is auditable code, not a model response.

- :material-check-decagram:{ .lg .middle } **Verifiable results**

    ---

    An always-on lineage spine and replay journal record every run.
    Set `BERNSTEIN_AUDIT=1` (or pass `--audit` to `bernstein run`) for an
    HMAC-chained audit log and receipts you can verify offline.

- :material-swap-horizontal:{ .lg .middle } **Any agent, any model**

    ---

    55 selectable CLI adapter names (see `bernstein adapters list`): Claude Code, Codex, OpenAI Agents SDK v2, Gemini, Cursor, Aider, GitHub Copilot, Devin Terminal, CLM gateway, AWS Q Developer, and more.
    Mix cheap local models with cloud models in the same run.

- :material-source-branch:{ .lg .middle } **Git worktree isolation**

    ---

    Each coding agent works in its own git worktree
    (artifact-mode tasks get an isolated plain directory).
    Changes pass through the merge gate when integrated; overlapping edits
    can still conflict. Parallel by default.

- :material-shield-check:{ .lg .middle } **Built-in verification**

    ---

    Janitor system checks tests, lint, types, and PII
    before any agent output lands in your codebase.

</div>

## Why as a forward-deployed-engineering tool

Bernstein is built for the forward-deployed engineering pattern:
parachute onto a client repo and stand up an AI engineering crew in
minutes. State lives in `.sdd/` - no server to provision. Per-agent
credential scoping keeps your keys out of the client's environment.
The broad adapter spread means the swarm runs on whichever CLI agent
the client already trusts (Claude Code, Codex, Gemini CLI, Aider,
and more). `BERNSTEIN_AUDIT=1` enables the HMAC-chained audit log
for offline client compliance review.

## Quick links

| | |
|---|---|
| :material-rocket-launch: [Install](getting-started/install.md) | Get Bernstein installed and verify it runs |
| :material-play-circle: [First run](getting-started/first-run.md) | Take Bernstein from "installed" to "first orchestrated task complete" |
| :material-wrench: [Configuration](operations/CONFIG.md) | bernstein.yaml reference |
| :material-puzzle: [Adapter Guide](adapters/ADAPTER_GUIDE.md) | Supported agents and how to add your own |
| :material-api: [API Reference](reference/openapi-reference.md) | Task server REST API |
| :material-book-open-variant: [Glossary](reference/GLOSSARY.md) | Definitions for terms used throughout the documentation |
| :material-connection: [Integrations](integrations.md) | what Bernstein bridges to, by the name you call it |
| :material-sitemap: [Architecture](architecture/ARCHITECTURE.md) | How Bernstein works under the hood |
| :material-state-machine: [Lifecycle FSM](architecture/LIFECYCLE.md) | Task and agent state machines with transition tables |
| :material-text-box-check: [What's New](whats-new.md) | Pointer to per-release notes under `docs/release-notes/` |
| :material-history: [Release notes](release-notes/unreleased.md) | One page per tagged version, plus what has landed since the newest tag |
| :material-shield-lock: [Air-gap installation](installation/air-gap.md) | Wheelhouse build, signed verification, `--profile airgap`, deny-all egress |
| :material-table-check: [Governance coverage](governance/coverage.md) | Which failure class each control prevents, the test that proves it, and what is left uncovered |
| :material-check-decagram: [Enforced invariants](invariants.md) | Falsifiable enforced properties paired with enforcing code paths, tests, and known limits |

## Links

- [Ask DeepWiki](https://deepwiki.com/sipyourdrink-ltd/bernstein)
- [Website](https://bernstein.run)
- [GitHub](https://github.com/sipyourdrink-ltd/bernstein)
- [PyPI](https://pypi.org/project/bernstein/)
- [npm](https://www.npmjs.com/package/bernstein-orchestrator)

---

Created by [Alex Chernysh](https://alexchernysh.com) ([@chernistry](https://github.com/chernistry), [@alex_chernysh on X](https://x.com/alex_chernysh)).
