<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-dark.webp">
  <img alt="Bernstein: An open-source governance layer for AI agents. Chords: Gm9, C13(♭9), Fmaj9/A, F6/9." src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-light.webp" width="820">
</picture>

<br>

> *"To achieve great things, two things are needed: a plan and not quite enough time."* - [attributed to](https://quoteinvestigator.com/2020/08/19/plan-time/) Leonard Bernstein (listen to the maestro [here](https://patefona.com/), completely free)

### an open-source governance layer for AI agents

[![CI](https://img.shields.io/github/actions/workflow/status/sipyourdrink-ltd/bernstein/ci.yml?branch=main&label=CI)](https://github.com/sipyourdrink-ltd/bernstein/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/bernstein)](https://pypi.org/project/bernstein/)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-3776ab)](https://python.org)
[![License](https://img.shields.io/github/license/sipyourdrink-ltd/bernstein)](https://github.com/sipyourdrink-ltd/bernstein/blob/main/LICENSE)
[![OpenSSF Scorecard](https://img.shields.io/ossf-scorecard/github.com/sipyourdrink-ltd/bernstein?label=openssf%20scorecard)](https://scorecard.dev/viewer/?uri=github.com/sipyourdrink-ltd/bernstein)
![built with Bernstein](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/built-with-bernstein.svg)
<a href="https://deepwiki.com/sipyourdrink-ltd/bernstein"><img src="https://devin.ai/assets/askdeepwiki.png" alt="Ask DeepWiki" height="20"/></a>

[website](https://bernstein.run) &middot; [demo](https://demo.bernstein.run) &middot; [docs](https://docs.bernstein.run/) &middot; [deepwiki](https://deepwiki.com/sipyourdrink-ltd/bernstein) &middot; [install](https://docs.bernstein.run/en/latest/getting-started/install/) &middot; [first run](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/getting-started/first-run.md) &middot; [plugins](https://github.com/sipyourdrink-ltd/bernstein-addons) &middot; [org-kit](https://github.com/sipyourdrink-ltd/bernstein-addons/tree/main/plugins/org-kit) &middot; [glossary](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/GLOSSARY.md) &middot; [limitations](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/KNOWN_LIMITATIONS.md) &middot; [name policy](https://github.com/sipyourdrink-ltd/bernstein/blob/main/TRADEMARKS.md) &middot; [discord](https://discord.gg/wawKsdTtJ)

[简体中文](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.zh-Hans.md) &middot; [繁體中文](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.zh-TW.md) &middot; [日本語](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.ja.md) &middot; [한국어](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.ko.md) &middot; [हिन्दी](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.hi.md) &middot; [বাংলা](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.bn.md) &middot; [Русский](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.ru.md) &middot; [Español](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.es.md) &middot; [Português](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.pt.md) &middot; [Deutsch](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.de.md) &middot; [Français](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.fr.md) &middot; [Italiano](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.it.md) &middot; [Nederlands](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.nl.md) &middot; [Polski](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.pl.md) &middot; [Svenska](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.sv.md) &middot; [Suomi](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.fi.md) &middot; [Українська](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.uk.md) &middot; [Türkçe](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.tr.md) &middot; [العربية](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.ar.md) &middot; [עברית](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.he.md) &middot; [Bahasa Indonesia](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.id.md) &middot; [Tiếng Việt](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.vi.md) &middot; [ไทย](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.th.md)

</div>

---

> **Status: beta.** Bernstein has one maintainer. Minor releases can change interfaces. Pin the version you use. [Report regressions](https://github.com/sipyourdrink-ltd/bernstein/issues).

Bernstein is an open-source governance layer for AI agents. It runs on policy as code: you write the policy - who may do what, what needs approval, what must be recorded - and Bernstein enforces it and produces the verifiable record. A deterministic scheduler - no model in the coordination loop - runs agents in parallel, gates what they produce, and records every step, so a run can be verified after the fact, offline, from the artifacts alone. CLI coding agents work out of the box (Claude Code, Codex, Gemini CLI and others), and the same layer governs any agent workload: the deliverable can be a diff, a research report, a dataset, or an audit evidence pack. Air-gap install profile included. Apache-2.0.

### install and run

```bash
uv tool install bernstein    # or: pipx install bernstein
bernstein demo               # zero-key local run (4 mock tasks); prints project path & run_id
# Inside the printed demo directory, sign and verify your own receipt offline:
openssl genpkey -algorithm ED25519 -out demo.key && openssl pkey -in demo.key -pubout -out demo.pub
bernstein verify run <run_id> --signing-key-path demo.key
bernstein verify receipt .sdd/runs/<run_id>/run-receipt.json --public-key demo.pub
```

To run against your own repository with an installed CLI agent, run `bernstein init`, set `goal:`, `cli:`, and `internal_llm_provider: none` in `bernstein.yaml`, switch to a working branch (`git switch -c bernstein/first-run`), check `bernstein doctor`, and run `bernstein run --worker backend`. Bernstein merges verified changes into the working branch and refuses merge-capable runs from the default branch.

pipx, pip, brew, dnf, npm, and Docker are covered in the [install guide](https://docs.bernstein.run/en/latest/getting-started/install/); the air-gapped wheelhouse has its own [air-gap guide](https://docs.bernstein.run/en/latest/installation/air-gap/). Operational checks (`doctor --json`, `worktrees list --no-size`, `worktrees sweep`, and declaration quarantine) live in the [doctor](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/doctor.md), [worktrees](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/worktrees.md#task-terminal-lane-sweep), and [quarantine](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/declaration-quarantine.md) guides.

[GHCR](https://ghcr.io/sipyourdrink-ltd/bernstein) &middot; [GitHub Codespaces](https://codespaces.new/sipyourdrink-ltd/bernstein?quickstart=1)

<img alt="Mock agents fix four seeded bugs, then the operator verifies the demo receipt offline" src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/demo-run/demo.gif" width="820">

The recording, receipt and public key are in [`docs/assets/demo-run/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/docs/assets/demo-run). This command verifies the recorded run offline using the demo key.

```bash
bernstein verify receipt docs/assets/demo-run/run-receipt.json \
    --public-key docs/assets/demo-run/run-receipt.pub.pem
```

`scripts/record_demo.sh` signs the receipt, joins the demo and verification clips and adjusts playback speed. If verification detects tampering, it returns `2` (`TAMPER DETECTED`).

In the [public browser demo](https://demo.bernstein.run/ui/tasks), open **Explore
run evidence** to move from Tasks to Agents, Audit and Review. The optional guide
explains what each view can show and links back to the local setup above. The
public demo runs mock agents; approvals and cost history are seeded examples.
The guide itself performs no checks or approvals. [Public demo walkthrough](docs/gui/public-demo.md).

Both dashboards read the task API. In `bernstein live`, the two columns scroll independently.

| ![A two-column terminal dashboard - agents with their live logs on the left, the task board on the right - with a full-width activity feed and a cost line underneath](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/tui-agents.png) | ![A browser dashboard listing sixty-two tasks with eleven running, one of them opened to its working-tree diff](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/webui-agents-diffs.png) |
|:---:|:---:|
| `BERNSTEIN_SERVER_URL="<task-server-url>"` `bernstein live` — the terminal dashboard, including remote cluster workers | `<task-server-url>/ui/` — browser dashboard already served by `bernstein run` when GUI assets are installed. Use `bernstein gui serve` only as a standalone server when no run is active on port 8052. |

On a [phone](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/mobile.md#layout-on-a-phone), open the menu to switch views. Tap a task to inspect its progress, logs or trace.

For an authenticated server, set `BERNSTEIN_AUTH_TOKEN` for `bernstein live` and `/api/v1/*` requests, or sign in via the browser login screen. [GUI authentication](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md#quickstart).

### at a glance

You can run the scheduler and keep the run record locally.

- **No LLM in the coordination loop.** The Python scheduler uses the plan and current task state to decide which tasks are ready.
- **Hardware key evidence.** Offline PIV custody and FIDO2 approval verifiers share the receipt protocol, with pinned trust and explicit time. Token custody does not raise TRACE trust levels. See [hardware key evidence](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/hardware-key-evidence.md).
- **Checkable after the fact.** Replay verification reports the first journal mismatch it finds. Set `BERNSTEIN_AUDIT=1` to add an HMAC-chained audit log.
- **Session workspaces.** By default, a batch with coding tasks gets a Git worktree. The checkout is separate, but commands still run with host permissions. An artifact-only batch gets a directory under `.sdd/workspaces/`. Disabling worktrees shares the checkout. See [sandbox options](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/sandbox.md).
- **Adapter selection.** Run `bernstein adapters list` to see 55 selectable CLI agent adapter names, including the `--prompt` wrapper.

The full list is on the [capabilities page](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md); the [feature matrix](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/FEATURE_MATRIX.md) is the exhaustive index.

The task server supports a persistent operator-controlled gate for new task claims; see the [guide](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/claim-admission.md).

Role-adapter policy supports an optional default allow-list for unlisted roles; see the [guide](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/role-adapter-policy.md).

### what a run looks like

Inspect the phases, roles and dependencies in [`.bernstein/workflows/audit-evidence-pack.yaml`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/.bernstein/workflows/audit-evidence-pack.yaml). From the repository root, preview the plan with `bernstein workflow run audit-evidence-pack --dry-run`.

```yaml
name: audit-evidence-pack
version: "1.0.0"

phases:
  - name: scope
    allowed_roles: [manager, architect]
  - name: collect
  - name: validate
    allowed_roles: [qa, security]
  - name: deliver
    allowed_roles: [security, manager]

nodes:
  define-control-inventory:
    phase: scope
    role: architect

  collect-audit-logs:
    phase: collect
    role: security
    depends_on: [define-control-inventory]

  # three more evidence streams collect in parallel:
  # collect-sboms-and-attestations, collect-runbooks-and-policies,
  # collect-eval-results

  assemble-pack:
    phase: validate
    role: docs
    depends_on:
      - collect-audit-logs
      - collect-sboms-and-attestations
      - collect-runbooks-and-policies
      - collect-eval-results

  mock-auditor-pass:
    phase: validate
    role: qa
    depends_on: [assemble-pack]

  remediate-findings:
    phase: collect
    role: docs
    depends_on:
      - source: mock-auditor-pass
        condition: "status == 'failed'"
    retry:
      max_attempts: 3
      until: "status == 'done'"

  sign-and-deliver:
    phase: deliver
    role: security
    depends_on:
      - source: mock-auditor-pass
        condition: "status == 'done'"
```

```mermaid
flowchart LR
    inv[define-control-inventory] --> logs[collect-audit-logs]
    inv --> sbom[collect-sboms-and-attestations]
    inv --> rb[collect-runbooks-and-policies]
    inv --> ev[collect-eval-results]
    logs --> pack[assemble-pack]
    sbom --> pack
    rb --> pack
    ev --> pack
    pack --> gate{mock-auditor-pass}
    gate -->|failed| fix["remediate-findings (retry x3)"]
    gate -->|done| sign[sign-and-deliver]
```

The preview lists `assemble-pack` in `validate`. Its `docs` role falls outside the phase’s allowed roles, `qa` and `security`. Applying the role filter excludes this task. An [artifact contract](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/artifacts.md) specifies the output and its checks. More examples are in [`.bernstein/scenarios/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/.bernstein/scenarios).

Retries preserve `dispatch_tier`; reopening a task can explicitly select a tier. See the [dispatch-tier contract](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/task-tier-classification.md#retry-and-reopen).

### prove a run

Determinism here is something you check, not something you take on faith. Run once with audit enabled, then verify what was recorded:

```bash
BERNSTEIN_AUDIT=1 bernstein -g "fix the failing test in tests/test_foo.py"
bernstein replay list                 # run ids recorded on disk
bernstein replay latest --verify      # recompute the journal head, name the first divergent step
bernstein lineage verify <run_id>     # recompute the always-on lineage spine
bernstein audit verify                # HMAC chain + Merkle seal (written because audit was enabled)
bernstein audit diagnose <run_id> --signal gate --sign-key KEY
                                      # sign the diagnosis with the supplied key
bernstein verify run <run_id> --signing-key-path key.pem   # sign one portable run receipt
bernstein verify receipt .sdd/runs/<run_id>/run-receipt.json  # verify it offline: file only
```

The journal is written on every run; the lineage spine is always on and gains an entry for each lineage-bearing step, so a short run can finish with a valid, empty spine. `bernstein audit verify` only has a chain to check when the run was started with `BERNSTEIN_AUDIT=1`, a compliance preset, or `bernstein run --audit`. The `--audit` flag belongs to `bernstein run`; on the `bernstein -g` form above, set the environment variable.

When you configure a signing key, Bernstein signs a [run receipt](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/deterministic-replay.md#signed-run-receipt-one-file-offline-verification) containing the journal head, the lineage head when present and an optional audit range. Pin the operator’s Ed25519 public key with `--public-key` to verify the signature offline. Without that pin the check establishes integrity only. The verifier returns `2` for detected tampering and reports the first divergent step when it can locate one. Proving completeness also requires an independent seal of the journal head and event count.

In the web UI, open **Governance** and use **Verify a receipt** to check a run receipt with the server. The browser shows the integrity-only verdict and the key source. See the [Governance operator guide](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#verifying-a-dropped-receipt).

For published artifacts, the [Article 50 evidence pack](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/compliance.md#article-50-content-credential-evidence-pack) collects pre-emitted content credentials for a UTC date range and reports gaps. An auditor can verify the ZIP and its signatures offline.

Try a [reliability receipt](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/eval/reliability.md) with `bernstein bench run golden-v1 --reliability 3 --stub-signer --out reliability.json`. This example uses a mock adapter that passes every attempt. `pass^3` reports the fraction of tasks that pass all three attempts. `pass@1` reports the fraction that pass at least once. Verify offline with `bernstein bench reliability-verify reliability.json`. The `bernstein eval --reliability` alias also requires `--stub-signer`.

Use `bernstein govern audit --format json` or `--format sarif` for machine-readable findings and `--strict --quiet` for a CI gate. See [govern audit](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#govern-audit-machine-readable-output-and-ci-gates). The `cosai` evidence pack includes the MCP threat classes from the pinned 2026-01-08 paper and states the remaining coverage gaps.

`bernstein delegation verify RUN` compares the receipt chain with the final
head and hop count sealed in the run manifest with the audit-key HMAC, detecting
tail deletion, substitution and post-close growth, including keyless rewrites of
the declaration. Removing the declaration leaves the run incomplete (exit `3`),
never valid. This does not detect replay of an older authentic snapshot or protect
against a writer holding the audit key. See the
[delegation verification workflow](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/delegation-verify.md).

`self-conformance-bench-v1` measures five benchmark-envelope tamper probes with signed controls and offline replay; see the [guide](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bench-envelope-conformance.md).

### how it works

Each goal moves through four stages:

1. **Decompose**. The manager splits a goal into tasks with roles, files and completion criteria.
2. **Spawn**. A coding session normally gets a [Git worktree](https://git-scm.com/docs/git-worktree). An artifact-only session gets a directory.
3. **Verify**. The janitor checks the configured conditions, such as passing tests or required files.
4. **Merge**. Changes can reach the target branch after the merge gates pass. The retry policy governs failed tasks.

When creating a subtask over REST, send an [`idempotency_key`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md#retry-a-subtask-split) and reuse it if the response is lost.

Why the scheduler is plain Python, and what that trades away: [why deterministic](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/WHY_DETERMINISTIC.md).

The cost tracker’s `can_spawn()` check returns `False` when corrected cumulative spending reaches or exceeds the configured budget stop threshold, even if no new tokens were reported. After a restart, saved token counts alone cannot reconstruct the exact cumulative cost previously reported for a given agent, task and model.

The live budget tracker and the `.tokens` reader both use the dedicated rate for `gpt-5.4-mini`.

For an in-process worker that exits naturally, the model-call ledger records whether it succeeded or failed and retains the available log tail. [Inspect a model-call record](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cost-optimization.md#cost-monitoring).

### everyday commands

```bash
cd your-project
bernstein init                    # set goal in bernstein.yaml unless using --from-plan
bernstein -g "Add rate limiting"  # agents spawn, work in parallel, verify, exit
bernstein live                    # watch progress in the TUI dashboard
bernstein run plan.yaml           # multi-stage plan: skip LLM planning, execute directly
bernstein stop                    # graceful shutdown with drain
```

If a task in a detached SSH run exits with a nonzero code, the task and the run fail. The task receipt records the exit code, and later tasks stay pending.

The full operator surface (PR automation, schedules, chat bridges, the autofix daemon) is in [operator commands](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/commands.md). [`bernstein mcp catalog install`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/mcp-catalog.md) warns when another managed ID has the same launch settings and version.

`bernstein workflow` runs declarative YAML DAGs of agent, command, and loop nodes - with resume support for interrupted runs:

```bash
bernstein workflow run idea-to-pr -g "Add JWT auth"   # prints run_id
bernstein workflow resume <run_id> -g "Add JWT auth" # picks up at the first non-completed node
```

The direct workflow CLI saves checkpoints in `runs/<run_id>/` relative to the current working directory. Resume validates the original manifest digest. For a run with a recorded goal digest, pass the exact original `-g` value, including with `-m`. You can omit `-g` for an originally empty goal or for an older run if no remaining agent prompt can use `{goal}`. See [workflow manifests](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflows.md). Cleanup nodes may set `always_run: true` to execute after a command or dispatch failure without turning an aborted run into a success (agent completion gating is tracked in [#6639](https://github.com/sipyourdrink-ltd/bernstein/issues/6639)).

A command loop resumes from its last checkpoint within the original iteration limit. If a command or condition may have run without a saved outcome, resume stops. A missing checkpoint also stops recovery if the loop could already have started. Review its effects before starting a new run.

`bernstein compliance controls` lists benchmark suites for each control and shows the latest complete measurement, when available. [Benchmark coverage](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/compliance/regulator-mapped-packs.md#cli-inspection)

Repository hygiene gates: `bernstein readme-l10n verify` fails a PR whose translated READMEs drifted from the English source (naming the stale section), `bernstein readme-l10n sync` rebinds them after an English edit. See [readme-l10n](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/playbooks/readme-l10n.md).

### supported agents

Claude Code, Codex CLI, Gemini CLI, GitHub Copilot CLI, Cursor, Aider, Goose, Muse Code, OpenAI Agents SDK, Amp, Cody, Continue, Devin Terminal, Junie, Kilo, Kiro, AWS Q Developer, Ollama, OpenCode, OpenHands, Open Interpreter, gptme, Plandex, AIChat, Letta Code, Qwen, and more. The [adapter index](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/adapters/index.md) carries install commands for 30 of them. `bernstein integrations list` enumerates all 57 wired-in integrations from `src/bernstein/adapters/registry.py`, the single source of truth for what resolves. 55 of them are selectable agent adapters; the other two rows are the `mock` test stub and the `self-hosted-endpoints` endpoint profile. `bernstein adapters list` prints `Selectable CLI agent adapter names: 55`. This counts selectable registry names, including the `agy`/`antigravity` alias pair and `generic`; it does not count unique upstream tools or prove that binaries are installed or admitted. Anything else with a `--prompt` flag works through the generic wrapper.

Mix local and cloud models in one run. `bernstein integrations list --installed` lists adapters whose binaries are on `PATH`.

With Codex, use `--model` to select a model available to your account. After a Codex task completes, Bernstein can recover token counts from the session log.

With Aider, the existing files that a task lists in `owned_files` open for editing without a confirmation prompt.

### beyond the front page

Everything deep lives on the [docs site](https://docs.bernstein.run/):

| page | what it covers |
|---|---|
| [capabilities](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md) | the full capability list: MCP server mode, signed agent cards, sandbox backends, artifact sinks, regulatory mappings |
| [Agent Manifest export](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-manifest.md) | `bernstein manifest export-agent` · `composition-only` · `0.2` COSE · `agent-manifest==0.15.0` |
| [`bernstein_create_task`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md) | `POST /api/v1/tasks` → `bernstein_claim` → `bernstein_complete` |
| [MCP server](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mcp/server.md) | local stdio server, plus a hosted read-only endpoint at `mcp.bernstein.run` for receipt verification with no install; questions about this repo can be asked over MCP through [DeepWiki](https://deepwiki.com/sipyourdrink-ltd/bernstein) |
| [who this is for](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/use-cases.md) | where the value lands, and where Bernstein is the wrong tool |
| [workflows](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflow-manifests.md) | declarative YAML DAGs of agent / command / loop nodes |
| [web UI](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md) | browser dashboard with task creation and review on the same API the TUI uses |
| [cluster worker health](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cluster-mode.md#worker-health-telemetry) (`bernstein worker`) | workers pause new task claims while their reported disk space, memory use or mesh latency is outside the configured thresholds |
| [Prometheus and Grafana](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/observability-overview.md#prometheus--grafana-wiring) | scrape `/metrics` and import a dashboard for task throughput, active agents, queue depth, and cost |
| [datasources](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/datasources.md) | read-only query receipts, plus a query driver that binds each result to the schema snapshot it was derived against |
| [agent catalogs](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-catalogs.md) | point roles at agent definitions outside the built-in templates - a generic YAML/SKILL.md directory, or a Claude Code plugin-layout tree |
| [integrations](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/integrations.md) | what Bernstein bridges to, by the name you call it: SCIM, OIDC, Vault, OPA/Cedar, SPIFFE, OpenTelemetry, MCP, A2A - with what is shipped, what is wired, and what is not planned |
| [companion plugins (`bernstein-addons`)](https://github.com/sipyourdrink-ltd/bernstein-addons) | optional companion plugins (`role-pack`, `sandcastle`, `brand-gate`) installed from source after trying core Bernstein |
| [plugins](https://github.com/sipyourdrink-ltd/bernstein/blob/main/community/awesome-bernstein-plugins.md) | plugin list and installation instructions |
| [security](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/security.md) | scorecard, fuzzing, hardening |
| [architecture](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/ARCHITECTURE.md) | how it works under the hood |
| [Compaction receipts](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/context-compaction.md) | `bernstein compaction log` records proactive savings only after the task server confirms the new description |
| [Tracked mentions](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mentions.md) | Directories, newsletters and citations |
| [A2A JSON-RPC](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/a2a-server.md) | opt-in A2A 1.0 task interface with retained 0.3 compatibility |

### why the name?

Bernstein is named after Leonard Bernstein, the American conductor and composer. The orchestrator coordinates a crew of AI agents the way Bernstein conducted the New York Philharmonic: every player on cue, the score deterministic, the conductor accountable for the result. The conductor metaphor describes Bernstein's orchestration capability for agent workloads that produce code, research reports, or datasets.

Bernstein started as a deterministic harness to prevent nondeterministic merges and unverified state across parallel coding agents. Apache-2.0. Releases and documentation: [bernstein.run](https://bernstein.run).

### we recommend

<a href="https://trace.agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a><a href="https://trace.agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a>
<a href="https://agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-light.svg?v=editorial-2#gh-light-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a><a href="https://agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-dark.svg?v=editorial-2#gh-dark-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a>
<a href="https://claude.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a><a href="https://claude.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a>

### contributing, support, license

PRs welcome; [CONTRIBUTING.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CONTRIBUTING.md) has setup and code style. Security reports go through [SECURITY.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/SECURITY.md). Contact: [forte@bernstein.run](mailto:forte@bernstein.run).

Citation metadata lives in [CITATION.cff](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CITATION.cff). License: [Apache-2.0](https://github.com/sipyourdrink-ltd/bernstein/blob/main/LICENSE); the project name is covered separately in [TRADEMARKS.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/TRADEMARKS.md).

---

[Alex Chernysh](https://alexchernysh.com) &middot; [GitHub](https://github.com/chernistry) &middot; [X](https://x.com/alex_chernysh) &middot; [bernstein.run](https://bernstein.run) &middot; [task notifications](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/notifications.md#role-task-subscriptions-sse)

<!-- mcp-name: io.github.sipyourdrink-ltd/bernstein -->

