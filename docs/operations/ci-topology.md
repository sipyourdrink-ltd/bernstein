# GitHub Actions workflow topology

<!-- AUTO-GENERATED: run `uv run python scripts/gen_workflow_topology.py --update` to refresh -->

This report lists the workflow graph surfaces reviewers need to inspect when CI topology changes.

Drift on `main` self-heals: `.github/workflows/ci-topology-heal.yml` regenerates this report
after workflow changes merge and opens a squash auto-merge PR when the committed copy is stale.

## Workflow Summary

| Workflow | Name | Triggers | Concurrency | Jobs |
| --- | --- | --- | --- | --- |
| .github/workflows/a2a-federation-e2e.yml | a2a-federation-e2e | pull_request, schedule, workflow_dispatch | {"cancel-in-progress": "true", "group": "a2a-federation-e2e-${{ github.ref }}"} | 1 |
| .github/workflows/adapter-conformance-canary.yml | Adapter conformance canary | schedule, workflow_dispatch | {"cancel-in-progress": "false", "group": "adapter-conformance-canary"} | 1 |
| .github/workflows/adapter-contract-drift.yml | Adapter contract drift | schedule, workflow_dispatch | {"cancel-in-progress": "true", "group": "adapter-contract-drift-${{ github.ref }}"} | 2 |
| .github/workflows/agent-manifest-conformance.yml | agent-manifest-conformance | pull_request, push | {"cancel-in-progress": "true", "group": "agent-manifest-${{ github.event.pull_request.number \|\| github.ref }}"} | 1 |
| .github/workflows/airgap-e2e.yml | Airgap E2E | pull_request, push, schedule, workflow_dispatch | {"cancel-in-progress": "true", "group": "airgap-e2e-${{ github.ref }}"} | 1 |
| .github/workflows/area-steward-review.yml | Area steward review | pull_request_target | {"cancel-in-progress": "true", "group": "area-steward-${{ github.event.pull_request.number }}"} | 1 |
| .github/workflows/auditor-conformance.yml | auditor-conformance | pull_request, push | {"cancel-in-progress": "true", "group": "auditor-conformance-${{ github.event.pull_request.number \|\| github.ref }}"} | 1 |
| .github/workflows/auto-heal.yml | Auto-heal v2 | workflow_call | - | 2 |
| .github/workflows/auto-release.yml | Auto-release | workflow_call | - | 5 |
| .github/workflows/bernstein-issues-decompose.yml | Bernstein Issue Decompose | issues | {"cancel-in-progress": "true", "group": "bernstein-decompose-${{ github.event.issue.number }}-${{ github.event.label.name }}"} | 4 |
| .github/workflows/bernstein-pr-review.yml | Bernstein PR Review | pull_request | {"cancel-in-progress": "true", "group": "bernstein-pr-${{ github.event.pull_request.number }}"} | 2 |
| .github/workflows/bisect-on-red.yml | Bisect on Red | workflow_call | - | 1 |
| .github/workflows/branch-protection-audit.yml | Branch protection audit | schedule, workflow_dispatch | {"cancel-in-progress": "true", "group": "branch-protection-audit-${{ github.ref }}"} | 1 |
| .github/workflows/ci-gate-stub.yml | CI gate stub | pull_request | {"cancel-in-progress": "true", "group": "ci-gate-stub-${{ github.event.pull_request.number \|\| github.ref }}"} | 2 |
| .github/workflows/ci-macos-nightly.yml | CI (macOS nightly) | schedule, workflow_dispatch | {"cancel-in-progress": "true", "group": "ci-macos-nightly-${{ github.event_name }}-${{ github.ref }}"} | 2 |
| .github/workflows/ci-post-merge-cadence.yml | CI post-merge cadence | schedule, workflow_dispatch | {"cancel-in-progress": "false", "group": "ci-post-merge-cadence"} | 1 |
| .github/workflows/ci-topology-heal.yml | CI topology heal | push, workflow_dispatch | {"cancel-in-progress": "true", "group": "ci-topology-heal"} | 1 |
| .github/workflows/ci-weekly-digest.yml | CI Weekly Digest | schedule, workflow_dispatch | {"cancel-in-progress": "false", "group": "ci-weekly-digest"} | 1 |
| .github/workflows/ci.yml | CI | merge_group, pull_request, push, workflow_dispatch | {"cancel-in-progress": "${{ github.event_name == 'pull_request' \|\| (github.event_name == 'push' && !startsWith(github.event.head_commit.message, 'chore(release)') && !startsWith(github.event.head_commit.message, 'release:')) }}", "group": "ci-${{ github.workflow }}-${{ github.event_name == 'pull_request' && format('pr-{0}-{1}', github.event.pull_request.number, github.event.pull_request.draft && 'draft' \|\| 'ready') \|\| (github.event_name == 'push' && !startsWith(github.event.head_commit.message, 'chore(release)') && !startsWith(github.event.head_commit.message, 'release:')) && format('branch-{0}', github.ref) \|\| format('branch-{0}-{1}', github.ref, github.sha) }}"} | 37 |
| .github/workflows/cifuzz-weekly.yml | CIFuzz (ClusterFuzzLite) | schedule, workflow_dispatch | {"cancel-in-progress": "true", "group": "cifuzz-weekly-${{ github.ref }}"} | 1 |
| .github/workflows/cleanup-runs.yml | Cleanup Action Runs | workflow_dispatch | {"cancel-in-progress": "false", "group": "cleanup-runs-${{ github.ref }}"} | 1 |
| .github/workflows/cluster-e2e.yml | cluster-e2e | pull_request, schedule, workflow_dispatch | {"cancel-in-progress": "true", "group": "cluster-e2e-${{ github.ref }}"} | 1 |
| .github/workflows/cluster-tunnel-e2e.yml | cluster-tunnel-e2e | schedule, workflow_dispatch | {"cancel-in-progress": "true", "group": "cluster-tunnel-e2e-${{ github.ref }}"} | 2 |
| .github/workflows/codeql.yml | CodeQL Security Analysis | pull_request, push, schedule | {"cancel-in-progress": "${{ github.event_name == 'pull_request' }}", "group": "codeql-${{ github.ref }}"} | 1 |
| .github/workflows/contract-drift-autofix.yml | Contract Drift Autofix | pull_request | {"cancel-in-progress": "true", "group": "contract-drift-${{ github.event.pull_request.number }}"} | 1 |
| .github/workflows/contributor-recognition.yml | Contributor recognition | schedule, workflow_dispatch | {"cancel-in-progress": "false", "group": "contributor-recognition"} | 1 |
| .github/workflows/coverage-ratchet-weekly.yml | Coverage ratchet (weekly floor bump) | schedule, workflow_dispatch | {"cancel-in-progress": "false", "group": "coverage-ratchet-weekly"} | 1 |
| .github/workflows/coverage-ratchet.yml | Coverage ratchet (total) | workflow_run | {"cancel-in-progress": "false", "group": "coverage-ratchet"} | 1 |
| .github/workflows/dependabot-auto-merge.yml | Dependabot Auto-merge | pull_request | {"cancel-in-progress": "true", "group": "dependabot-merge-${{ github.event.pull_request.number }}"} | 1 |
| .github/workflows/dependency-review.yml | Dependency Review | pull_request | {"cancel-in-progress": "true", "group": "dependency-review-${{ github.event.pull_request.number \|\| github.ref }}"} | 1 |
| .github/workflows/detached-workflow-canary.yml | Detached workflow canary | schedule, workflow_dispatch | {"cancel-in-progress": "false", "group": "detached-workflow-canary-${{ github.ref }}"} | 1 |
| .github/workflows/docs-build.yml | docs-build | pull_request, push, workflow_dispatch | {"cancel-in-progress": "true", "group": "docs-build-${{ github.ref }}"} | 1 |
| .github/workflows/docs-drift.yml | docs-drift | pull_request, push, schedule, workflow_dispatch | {"cancel-in-progress": "true", "group": "docs-drift-${{ github.ref }}"} | 2 |
| .github/workflows/docs-observability-snapshot.yml | Observability snapshot | workflow_dispatch | {"cancel-in-progress": "false", "group": "docs-observability-snapshot"} | 1 |
| .github/workflows/docs-requirements-staleness-weekly.yml | docs-requirements-staleness-weekly | schedule, workflow_dispatch | {"cancel-in-progress": "false", "group": "docs-requirements-staleness-${{ github.ref }}"} | 1 |
| .github/workflows/eval-weekly.yml | eval-weekly | schedule, workflow_dispatch | {"cancel-in-progress": "false", "group": "eval-weekly-${{ github.ref }}"} | 3 |
| .github/workflows/feature-matrix-drift.yml | Feature matrix drift | pull_request, push | {"cancel-in-progress": "true", "group": "feature-matrix-drift-${{ github.event.pull_request.number \|\| github.ref }}"} | 1 |
| .github/workflows/hotfix-r-tracker.yml | Hotfix R-counter | push | {"cancel-in-progress": "false", "group": "hotfix-r-tracker-${{ github.sha }}"} | 1 |
| .github/workflows/install-smoke-rpm-nightly.yml | CI (RPM smoke nightly) | schedule, workflow_dispatch | {"cancel-in-progress": "true", "group": "install-smoke-rpm-nightly-${{ github.workflow }}-${{ github.ref }}"} | 2 |
| .github/workflows/issue-shelf.yml | Issue shelf | issues, schedule, workflow_dispatch | {"cancel-in-progress": "false", "group": "issue-shelf"} | 1 |
| .github/workflows/license-compliance.yml | License Compliance | pull_request, push | {"cancel-in-progress": "true", "group": "license-${{ github.ref }}"} | 1 |
| .github/workflows/main-sha-marker.yml | Main SHA marker | push | {"cancel-in-progress": "false", "group": "main-sha-marker-${{ github.sha }}"} | 1 |
| .github/workflows/mutation-fixed.yml | Mutation (fixed critical paths) | schedule, workflow_dispatch | {"cancel-in-progress": "true", "group": "mutation-fixed-${{ github.workflow }}-${{ github.ref }}"} | 1 |
| .github/workflows/nightly-canary.yml | Nightly real-run canary | schedule, workflow_dispatch | {"cancel-in-progress": "false", "group": "nightly-canary"} | 1 |
| .github/workflows/nightly-deep-tests.yml | Nightly deep tests | schedule, workflow_dispatch | {"cancel-in-progress": "true", "group": "nightly-deep-tests"} | 8 |
| .github/workflows/nightly-drift-sweep.yml | Nightly drift sweep | schedule, workflow_dispatch | {"cancel-in-progress": "false", "group": "nightly-drift-sweep"} | 1 |
| .github/workflows/pentest.yml | Adversarial Pen-Test Suite | workflow_dispatch | {"cancel-in-progress": "false", "group": "pentest-${{ github.ref }}"} | 1 |
| .github/workflows/post-ci-dispatcher.yml | Post-CI dispatcher | workflow_run | {"cancel-in-progress": "false", "group": "post-ci-dispatcher-${{ github.event.workflow_run.head_sha }}"} | 4 |
| .github/workflows/pr-labels.yml | PR labels | pull_request_target, workflow_dispatch | {"cancel-in-progress": "true", "group": "pr-labels-${{ github.event.pull_request.number \|\| inputs.pr_number }}"} | 1 |
| .github/workflows/pr-observability-summary.yml | PR observability summary | pull_request, workflow_dispatch | {"cancel-in-progress": "true", "group": "pr-observability-${{ github.event.pull_request.number \|\| github.event.inputs.pr_number }}"} | 1 |
| .github/workflows/pr-policy.yml | PR policy | pull_request | {"cancel-in-progress": "${{ github.event_name == 'pull_request' }}", "group": "pr-policy-${{ github.event.pull_request.number }}"} | 2 |
| .github/workflows/pr-publish.yml | Publish PR observability and autosync | workflow_run | - | 4 |
| .github/workflows/pr-queue-hygiene.yml | PR queue hygiene | schedule, workflow_dispatch | {"cancel-in-progress": "false", "group": "pr-queue-hygiene"} | 1 |
| .github/workflows/project-pulse.yml | Project pulse | workflow_dispatch | {"cancel-in-progress": "false", "group": "project-pulse"} | 1 |
| .github/workflows/publish-docker.yml | Publish Docker Image | release, workflow_dispatch | {"cancel-in-progress": "false", "group": "publish-docker-${{ github.ref }}"} | 3 |
| .github/workflows/publish-extension.yml | Publish VS Code Extension | push, workflow_dispatch | {"cancel-in-progress": "false", "group": "publish-extension-${{ github.ref }}"} | 2 |
| .github/workflows/publish-homebrew.yml | Publish Homebrew Formula | release, workflow_dispatch | {"cancel-in-progress": "false", "group": "publish-homebrew-${{ github.ref }}"} | 2 |
| .github/workflows/publish.yml | Publish | push, workflow_dispatch | - | 14 |
| .github/workflows/quorum-rerun.yml | quorum rerun | pull_request_review, schedule, workflow_dispatch | {"cancel-in-progress": "false", "group": "quorum-rerun-${{ github.event.pull_request.number \|\| 'sweep' }}"} | 1 |
| .github/workflows/quorum.yml | quorum | merge_group, pull_request, pull_request_review, workflow_dispatch | {"cancel-in-progress": "true", "group": "quorum-${{ github.event.pull_request.number \|\| inputs.pr \|\| github.event.merge_group.head_ref \|\| github.ref }}"} | 1 |
| .github/workflows/reconcile-release.yml | Reconcile release drift | schedule, workflow_dispatch | {"cancel-in-progress": "false", "group": "reconcile-release"} | 2 |
| .github/workflows/release-major-minor.yml | Major/Minor Release | workflow_dispatch | {"cancel-in-progress": "false", "group": "release-major-minor-${{ github.ref }}"} | 2 |
| .github/workflows/rendering-lane.yml | Rendering lane | pull_request, workflow_dispatch | {"cancel-in-progress": "true", "group": "rendering-${{ github.event_name == 'pull_request' && format('pr-{0}', github.event.pull_request.number) \|\| format('branch-{0}-{1}', github.ref, github.sha) }}"} | 1 |
| .github/workflows/required-check-canary.yml | Required-check name canary | pull_request, schedule, workflow_dispatch | {"cancel-in-progress": "true", "group": "required-check-canary-${{ github.event.pull_request.number \|\| github.ref }}"} | 1 |
| .github/workflows/runner-canary.yml | Runner canary | schedule, workflow_dispatch | - | 1 |
| .github/workflows/sbom.yml | SBOM | release, workflow_dispatch | {"cancel-in-progress": "false", "group": "sbom-${{ github.ref }}"} | 2 |
| .github/workflows/scorecard.yml | OSSF Scorecard | branch_protection_rule, schedule, workflow_dispatch | {"cancel-in-progress": "true", "group": "scorecard-${{ github.ref }}"} | 2 |
| .github/workflows/security-control-reachability.yml | Security control reachability | pull_request, push | {"cancel-in-progress": "true", "group": "security-control-reachability-${{ github.event.pull_request.number \|\| github.ref }}"} | 1 |
| .github/workflows/soc2-evidence-weekly.yml | soc2-evidence-weekly | schedule, workflow_dispatch | {"cancel-in-progress": "false", "group": "soc2-evidence-${{ github.ref }}"} | 2 |
| .github/workflows/spa-bundle-freshness.yml | SPA bundle freshness | merge_group, pull_request, push | {"cancel-in-progress": "true", "group": "spa-bundle-freshness-${{ github.event.pull_request.number \|\| github.ref }}"} | 1 |
| .github/workflows/spiffe-extra-e2e.yml | SPIFFE Extra E2E | pull_request, push, workflow_dispatch | {"cancel-in-progress": "true", "group": "spiffe-extra-e2e-${{ github.ref }}"} | 1 |
| .github/workflows/stale.yml | Stale cleanup | schedule | {"cancel-in-progress": "false", "group": "stale-${{ github.ref }}"} | 1 |
| .github/workflows/static-analysis-extended.yml | static-analysis (extended) | push, schedule, workflow_dispatch | {"cancel-in-progress": "${{ github.event_name == 'pull_request' }}", "group": "static-analysis-extended-${{ github.ref }}"} | 5 |
| .github/workflows/trace-conformance.yml | trace-conformance | pull_request, push | {"cancel-in-progress": "true", "group": "trace-conformance-${{ github.event.pull_request.number \|\| github.ref }}"} | 1 |
| .github/workflows/trivy-fs.yml | Trivy (filesystem) | push, schedule, workflow_dispatch | - | 1 |
| .github/workflows/trufflehog.yml | trufflehog (secret scanning) | pull_request, push, schedule, workflow_dispatch | {"cancel-in-progress": "${{ github.event_name == 'pull_request' }}", "group": "trufflehog-${{ github.ref }}"} | 1 |
| .github/workflows/trunk-health-slo.yml | Trunk Health SLO | schedule, workflow_dispatch | {"cancel-in-progress": "true", "group": "trunk-health-slo"} | 1 |
| .github/workflows/typecheck-ts.yml | TypeScript typecheck | merge_group, pull_request, push | {"cancel-in-progress": "true", "group": "typecheck-ts-${{ github.event.pull_request.number \|\| github.ref }}"} | 1 |
| .github/workflows/verify-trusted-main-ref.yml | Verify trusted main ref | workflow_call | - | 1 |
| .github/workflows/volunteer-verify.yml | Volunteer receipt verification check run | pull_request_target | {"cancel-in-progress": "true", "group": "volunteer-verify-${{ github.event.pull_request.number }}"} | 1 |
| .github/workflows/webui-regression.yml | Web UI regression | pull_request, workflow_dispatch | {"cancel-in-progress": "true", "group": "webui-regression-${{ github.event.pull_request.number \|\| github.ref }}"} | 1 |
| .github/workflows/webui-render-recapture.yml | Web UI render recapture | pull_request, workflow_dispatch | {"cancel-in-progress": "true", "group": "webui-render-recapture-${{ github.event.pull_request.number \|\| github.ref }}"} | 1 |
| .github/workflows/zizmor.yml | zizmor (workflow static analysis) | pull_request, push, schedule, workflow_dispatch | {"cancel-in-progress": "${{ github.event_name == 'pull_request' }}", "group": "zizmor-${{ github.ref }}"} | 1 |

## Check Emitters

| Workflow | Checks |
| --- | --- |
| .github/workflows/a2a-federation-e2e.yml | a2a-federation-e2e: a2a-federation-e2e (${{ matrix.os }}) |
| .github/workflows/adapter-conformance-canary.yml | canary: Canary matrix |
| .github/workflows/adapter-contract-drift.yml | aggregate: Aggregate drift report<br>check: ${{ matrix.adapter }} |
| .github/workflows/agent-manifest-conformance.yml | pinned-contract |
| .github/workflows/airgap-e2e.yml | airgap-e2e: Airgap E2E (Linux, real cosign + gpg + unshare) |
| .github/workflows/area-steward-review.yml | request-steward: Request docs steward review |
| .github/workflows/auditor-conformance.yml | auditor-conformance: auditor conformance |
| .github/workflows/auto-heal.yml | heal: Apply chosen strategy<br>triage: Triage and classify |
| .github/workflows/auto-release.yml | alert-on-stale-release-trigger: Alert on stale release trigger<br>detect-stale-alerts: Detect open auto-release-skipped issues<br>gate: Release gate<br>release: Tag release<br>sweep-stale-alerts-on-success: Close auto-release-skipped issues on green main |
| .github/workflows/bernstein-issues-decompose.yml | decompose: Implement approved issue plan<br>plan: Plan issue decomposition<br>reject-untrusted-issue: Reject untrusted issue decomposition<br>scope_gate: Require approved file scope |
| .github/workflows/bernstein-pr-review.yml | fork-notice: Review with Bernstein (did not run: fork PR, credential withheld)<br>review: Review with Bernstein |
| .github/workflows/bisect-on-red.yml | bisect: Identify culprit PR |
| .github/workflows/branch-protection-audit.yml | audit: Branch protection audit |
| .github/workflows/ci-gate-stub.yml | ci-gate: ${{ needs.classify.outputs.all_ignored == 'true' && 'CI gate' \|\| 'CI gate stub (not applicable)' }}<br>classify: Classify diff against ci.yml paths-ignore |
| .github/workflows/ci-macos-nightly.yml | open-failure-issue: Open / update macOS nightly failure issue<br>test-macos-nightly: Test (macOS, Python ${{ matrix.python-version }}, shard ${{ matrix.shard }}) |
| .github/workflows/ci-post-merge-cadence.yml | dispatch: Dispatch full main CI if needed |
| .github/workflows/ci-topology-heal.yml | heal: Regenerate topology report |
| .github/workflows/ci-weekly-digest.yml | digest: Build and publish weekly digest |
| .github/workflows/ci.yml | acp-conformance: ACP v1 conformance<br>actionlint: Workflow lint<br>adapter-conformance-windows: Adapter conformance + e2e (windows)<br>adapter-integration: Adapter integration (fake-CLI)<br>adapter-integration-macos: Adapter integration (fake-CLI, macOS)<br>bandit: Bandit (security)<br>beartype: Beartype (type contracts)<br>ci-gate: ${{ github.event_name == 'pull_request' && github.event.pull_request.draft && 'CI deferred (draft)' \|\| 'CI gate' }}<br>close-ci-issues: Close resolved CI issues<br>coverage-report: Coverage report<br>dead-code: Dead code (Vulture)<br>determine-changes: Determine changes<br>diff-coverage: Diff coverage report<br>dist-size: Package size check<br>gate-evasion: Gate-evasion baseline<br>install-smoke-pipx: Install smoke - pipx (${{ matrix.os }}, Python ${{ matrix.python-version }})<br>install-smoke-rpm: Install smoke - RPM (${{ matrix.image }})<br>install-smoke-uv: Install smoke - uv tool (${{ matrix.os }})<br>integration-tests: Integration tests<br>lineage-gate: Lineage Gate<br>lint: Lint<br>mutmut-diff: Mutation report (diff-only)<br>mypy-strict-zone: mypy strict (lineage substrate)<br>pip-audit: pip-audit (deps)<br>plan-affected-tests: Plan affected tests<br>property-tests: Property tests (Hypothesis smoke)<br>proto-drift: Proto codegen drift<br>pyright-strict-zone: Pyright strict (security + cluster)<br>repo-hygiene: Repo hygiene<br>schemathesis-smoke: Schemathesis smoke<br>semgrep: Semgrep (custom rules)<br>snapshot-tests: Snapshot tests (syrupy)<br>spelling: Spelling (typos)<br>test: Test (${{ matrix.os }}, Python ${{ matrix.python-version }}, shard ${{ matrix.shard }})<br>test-macos: Test (macos-15-intel, Python 3.13, shard ${{ matrix.shard }})<br>typecheck: Type check report<br>verify-cli: Verify CLI suite & standalone wheels |
| .github/workflows/cifuzz-weekly.yml | cifuzz: Build and run fuzzers |
| .github/workflows/cleanup-runs.yml | cleanup |
| .github/workflows/cluster-e2e.yml | cluster-e2e: cluster-e2e (linux) |
| .github/workflows/cluster-tunnel-e2e.yml | cluster-tunnel-e2e: cluster-tunnel-e2e (linux)<br>trusted-source |
| .github/workflows/codeql.yml | analyze: CodeQL (${{ matrix.language }}) |
| .github/workflows/contract-drift-autofix.yml | autofix: Detect and patch contract drift |
| .github/workflows/contributor-recognition.yml | render: Collect and render the recognition drafts |
| .github/workflows/coverage-ratchet-weekly.yml | bump: Bump diff-coverage floor and open review PR |
| .github/workflows/coverage-ratchet.yml | ratchet: Total coverage ratchet |
| .github/workflows/dependabot-auto-merge.yml | auto-merge |
| .github/workflows/dependency-review.yml | review: Dependency review |
| .github/workflows/detached-workflow-canary.yml | canary: Detached workflow canary |
| .github/workflows/docs-build.yml | build: mkdocs build --strict |
| .github/workflows/docs-drift.yml | drift-check: Run drift check<br>drift-publish: Publish drift surfaces |
| .github/workflows/docs-observability-snapshot.yml | snapshot: Capture snapshot |
| .github/workflows/docs-requirements-staleness-weekly.yml | staleness: recompile and diff |
| .github/workflows/eval-weekly.yml | bench: bench (full)<br>preflight: preflight (gate)<br>smoke: smoke (synthetic) |
| .github/workflows/feature-matrix-drift.yml | matrix-rows: registered CLI commands have a matrix row |
| .github/workflows/hotfix-r-tracker.yml | track: Detect hotfix-begets-hotfix |
| .github/workflows/install-smoke-rpm-nightly.yml | install-smoke-rpm-nightly: Install smoke - RPM nightly (${{ matrix.image }})<br>open-failure-issue: Open / update RPM smoke nightly failure issue |
| .github/workflows/issue-shelf.yml | shelf |
| .github/workflows/license-compliance.yml | license-check: License check |
| .github/workflows/main-sha-marker.yml | marker: Main SHA marker |
| .github/workflows/mutation-fixed.yml | mutate: ${{ matrix.module }} |
| .github/workflows/nightly-canary.yml | canary: Real-run canary |
| .github/workflows/nightly-deep-tests.yml | bandit-medium-and-high: Bandit (full -ll, advisory)<br>crosshair-pure-fns: CrossHair (concolic, deep)<br>hypothesis-deep: Hypothesis (deep, 1000 examples)<br>mutmut-full: Mutation (full repo, advisory)<br>pip-audit-deep: pip-audit (full closure)<br>schemathesis-deep: Schemathesis (deep, full sweep)<br>stress-leak-suite: Stress + resource-leak suite (TC-C)<br>unit-python-314: Unit tests (Python 3.14, shard ${{ matrix.shard }}) |
| .github/workflows/nightly-drift-sweep.yml | sweep: Open drift-sweep PR if mirrors drifted |
| .github/workflows/pentest.yml | pentest: Pen-test: ${{ github.event.inputs.suite \|\| 'all' }} |
| .github/workflows/post-ci-dispatcher.yml | auto-heal: Auto-heal v2<br>auto-release: Auto-release<br>bisect-on-red: Bisect on red<br>meta: Resolve upstream metadata |
| .github/workflows/pr-labels.yml | label |
| .github/workflows/pr-observability-summary.yml | summary: Build observability summary |
| .github/workflows/pr-policy.yml | autosync: Compute autosync drift<br>pr-policy: PR policy |
| .github/workflows/pr-publish.yml | autosync<br>comment<br>prepare<br>verify-autosync |
| .github/workflows/pr-queue-hygiene.yml | hygiene |
| .github/workflows/project-pulse.yml | pulse: Collect and publish the project pulse |
| .github/workflows/publish-docker.yml | publish: Build and push image to GHCR<br>request-registry-listing: Request the MCP registry listing<br>trusted-source |
| .github/workflows/publish-extension.yml | publish<br>trusted-source |
| .github/workflows/publish-homebrew.yml | trusted-source<br>update-formula: Update Homebrew formula |
| .github/workflows/publish.yml | build: Build<br>dispatch-homebrew: Dispatch Homebrew after PyPI publication<br>github-release: Create GitHub Release<br>protocol-gate: Protocol Compatibility Gate<br>publish: Publish to PyPI<br>publish-copr: Publish RPM to Copr<br>publish-mcp-registry: Publish MCP registry listing<br>publish-npm: Publish npm wrapper<br>registry-readiness: Check the artifacts the MCP registry listing names<br>rpm-install-smoke: RPM install smoke (${{ matrix.image }})<br>test: Verify tests pass<br>trusted-rpm-source<br>trusted-source<br>version-check: Verify tag matches pyproject.toml |
| .github/workflows/quorum-rerun.yml | rerun |
| .github/workflows/quorum.yml | quorum: quorum |
| .github/workflows/reconcile-release.yml | environment-waits: Report environment waits over 24 hours<br>reconcile: Compare pyproject.toml vs published channels |
| .github/workflows/release-major-minor.yml | carry-preview: Check carried release candidate<br>release: ${{ inputs.bump }} release |
| .github/workflows/rendering-lane.yml | rendering: Rendering fetcher (browser-backed) |
| .github/workflows/required-check-canary.yml | verify: Required-check name canary |
| .github/workflows/runner-canary.yml | canary: Runner canary |
| .github/workflows/sbom.yml | sbom: Generate SBOM<br>trusted-source |
| .github/workflows/scorecard.yml | analysis: Scorecard analysis<br>upload: Filter suppressions and upload to Code Scanning |
| .github/workflows/security-control-reachability.yml | gate: Unreached security controls (#5053) |
| .github/workflows/soc2-evidence-weekly.yml | pack: generate evidence pack<br>preflight: preflight (gate) |
| .github/workflows/spa-bundle-freshness.yml | rebuild: shipped bundle matches the lockfile |
| .github/workflows/spiffe-extra-e2e.yml | spiffe-extra-e2e: SPIFFE extra E2E (built wheel, extra-present + no-extra suites) |
| .github/workflows/stale.yml | stale |
| .github/workflows/static-analysis-extended.yml | perflint: perflint (hot-path antipatterns)<br>refurb: refurb (idioms)<br>semgrep: Semgrep (CE rules)<br>trivy-iac: Trivy (IaC)<br>vulture: vulture (dead code) |
| .github/workflows/trace-conformance.yml | trace-tests: trace-tests verify |
| .github/workflows/trivy-fs.yml | trivy-fs: Trivy (filesystem) |
| .github/workflows/trufflehog.yml | trufflehog: trufflehog scan |
| .github/workflows/trunk-health-slo.yml | compute: Compute trunk red-rate and toggle the andon marker |
| .github/workflows/typecheck-ts.yml | typecheck: typecheck (${{ matrix.package }}) |
| .github/workflows/verify-trusted-main-ref.yml | verify |
| .github/workflows/volunteer-verify.yml | verify: Verify volunteer receipt |
| .github/workflows/webui-regression.yml | test: Web UI component and browser tests |
| .github/workflows/webui-render-recapture.yml | recapture: Recapture the web UI renders |
| .github/workflows/zizmor.yml | zizmor: zizmor static analysis |

## Permissions And Secrets

| Workflow | Permissions | Secrets |
| --- | --- | --- |
| .github/workflows/a2a-federation-e2e.yml | workflow: {"contents": "read"} | - |
| .github/workflows/adapter-conformance-canary.yml | workflow: {"contents": "read"}<br>canary: {"contents": "write", "issues": "write", "pull-requests": "write"} | BERNSTEIN_AUTOSYNC_TOKEN, GITHUB_TOKEN |
| .github/workflows/adapter-contract-drift.yml | workflow: {"contents": "read"}<br>aggregate: {"contents": "read", "issues": "write"}<br>check: {"contents": "read"} | ADAPTER_CONTRACT_ANTHROPIC_API_KEY, ADAPTER_CONTRACT_GEMINI_API_KEY, ADAPTER_CONTRACT_OPENAI_API_KEY, GITHUB_TOKEN |
| .github/workflows/agent-manifest-conformance.yml | workflow: {"contents": "read"} | - |
| .github/workflows/airgap-e2e.yml | workflow: {"contents": "read"} | - |
| .github/workflows/area-steward-review.yml | request-steward: {"pull-requests": "write"} | GITHUB_TOKEN |
| .github/workflows/auditor-conformance.yml | workflow: {"contents": "read"} | - |
| .github/workflows/auto-heal.yml | heal: {"attestations": "write", "contents": "write", "id-token": "write", "pull-requests": "write"}<br>triage: {"actions": "read", "contents": "read", "pull-requests": "read"} | BERNSTEIN_AUTOSYNC_TOKEN, GITHUB_TOKEN |
| .github/workflows/auto-release.yml | alert-on-stale-release-trigger: {"contents": "read", "issues": "write"}<br>detect-stale-alerts: {"contents": "read", "issues": "read"}<br>gate: {"contents": "read"}<br>release: {"actions": "write", "contents": "write"}<br>sweep-stale-alerts-on-success: {"contents": "read", "issues": "write"} | GITHUB_TOKEN |
| .github/workflows/bernstein-issues-decompose.yml | workflow: {"contents": "read"}<br>decompose: {"contents": "write", "issues": "write", "pull-requests": "write"}<br>plan: {"contents": "read"}<br>reject-untrusted-issue: {"issues": "write"}<br>scope_gate: {"issues": "write"} | ANTHROPIC_API_KEY, BERNSTEIN_AUTOSYNC_TOKEN, GOOGLE_API_KEY, OPENAI_API_KEY |
| .github/workflows/bernstein-pr-review.yml | workflow: {"contents": "read"}<br>review: {"contents": "read", "pull-requests": "write"} | ANTHROPIC_API_KEY |
| .github/workflows/bisect-on-red.yml | bisect: {"contents": "read", "issues": "write", "pull-requests": "write"} | - |
| .github/workflows/branch-protection-audit.yml | audit: {"contents": "read", "issues": "write"} | BRANCH_PROTECTION_AUDIT_TOKEN |
| .github/workflows/ci-gate-stub.yml | workflow: {"contents": "read"}<br>ci-gate: {"contents": "read"}<br>classify: {"contents": "read", "pull-requests": "read"} | - |
| .github/workflows/ci-macos-nightly.yml | workflow: {"contents": "read"}<br>open-failure-issue: {"contents": "read", "issues": "write"}<br>test-macos-nightly: {"contents": "read"} | GITHUB_TOKEN |
| .github/workflows/ci-post-merge-cadence.yml | dispatch: {"actions": "write"} | - |
| .github/workflows/ci-topology-heal.yml | workflow: {"contents": "read"}<br>heal: {"contents": "write", "pull-requests": "write"} | BERNSTEIN_AUTOSYNC_TOKEN, GITHUB_TOKEN |
| .github/workflows/ci-weekly-digest.yml | digest: {"actions": "read", "contents": "read", "issues": "write"} | - |
| .github/workflows/ci.yml | workflow: {"contents": "read"}<br>acp-conformance: {"contents": "read"}<br>actionlint: {"contents": "read"}<br>adapter-conformance-windows: {"contents": "read"}<br>adapter-integration: {"contents": "read"}<br>adapter-integration-macos: {"contents": "read"}<br>bandit: {"contents": "read"}<br>beartype: {"contents": "read"}<br>ci-gate: {"contents": "read"}<br>close-ci-issues: {"contents": "read", "issues": "write"}<br>coverage-report: {"contents": "read"}<br>dead-code: {"contents": "read"}<br>determine-changes: {"contents": "read"}<br>diff-coverage: {"contents": "read"}<br>dist-size: {"contents": "read"}<br>gate-evasion: {"contents": "read"}<br>install-smoke-pipx: {"contents": "read"}<br>install-smoke-rpm: {"contents": "read"}<br>install-smoke-uv: {"contents": "read"}<br>integration-tests: {"contents": "read"}<br>lineage-gate: {"contents": "read"}<br>lint: {"contents": "read"}<br>mutmut-diff: {"contents": "read"}<br>mypy-strict-zone: {"contents": "read"}<br>pip-audit: {"contents": "read"}<br>plan-affected-tests: {"contents": "read"}<br>property-tests: {"contents": "read"}<br>proto-drift: {"contents": "read"}<br>pyright-strict-zone: {"contents": "read"}<br>repo-hygiene: {"contents": "read"}<br>schemathesis-smoke: {"contents": "read"}<br>semgrep: {"contents": "read"}<br>snapshot-tests: {"contents": "read"}<br>spelling: {"contents": "read"}<br>test: {"contents": "read"}<br>test-macos: {"contents": "read"}<br>typecheck: {"contents": "read"}<br>verify-cli: {"contents": "read"} | CODECOV_TOKEN, GITHUB_TOKEN |
| .github/workflows/cifuzz-weekly.yml | workflow: {"contents": "read"}<br>cifuzz: {"actions": "read", "contents": "read"} | GITHUB_TOKEN |
| .github/workflows/cleanup-runs.yml | workflow: {"contents": "read"}<br>cleanup: {"actions": "write"} | GITHUB_TOKEN |
| .github/workflows/cluster-e2e.yml | workflow: {"contents": "read"} | - |
| .github/workflows/cluster-tunnel-e2e.yml | workflow: {"contents": "read"}<br>trusted-source: {"contents": "read"} | CF_TUNNEL_HOSTNAME, CF_TUNNEL_TOKEN |
| .github/workflows/codeql.yml | workflow: {"contents": "read"}<br>analyze: {"actions": "read", "contents": "read", "security-events": "write"} | - |
| .github/workflows/contract-drift-autofix.yml | workflow: {"contents": "read"}<br>autofix: {"contents": "write", "issues": "write", "pull-requests": "write"} | BOT_PAT, GITHUB_TOKEN |
| .github/workflows/contributor-recognition.yml | render: {"contents": "read", "issues": "write"} | - |
| .github/workflows/coverage-ratchet-weekly.yml | bump: {"contents": "write", "pull-requests": "write"} | BERNSTEIN_AUTOSYNC_TOKEN, GITHUB_TOKEN |
| .github/workflows/coverage-ratchet.yml | ratchet: {"actions": "read", "contents": "write", "pull-requests": "write"} | BERNSTEIN_AUTOSYNC_TOKEN, GITHUB_TOKEN |
| .github/workflows/dependabot-auto-merge.yml | workflow: {"contents": "read"}<br>auto-merge: {"contents": "write", "pull-requests": "write"} | GITHUB_TOKEN |
| .github/workflows/dependency-review.yml | workflow: {"contents": "read"}<br>review: {"contents": "read", "pull-requests": "write"} | - |
| .github/workflows/detached-workflow-canary.yml | workflow: {"contents": "read"}<br>canary: {"actions": "read", "contents": "read"} | GITHUB_TOKEN |
| .github/workflows/docs-build.yml | workflow: {"contents": "read"} | - |
| .github/workflows/docs-drift.yml | workflow: {"contents": "read"}<br>drift-check: {"contents": "read"}<br>drift-publish: {"contents": "read", "issues": "write", "pull-requests": "write"} | - |
| .github/workflows/docs-observability-snapshot.yml | workflow: {"contents": "read"}<br>snapshot: {"contents": "write", "pull-requests": "write", "security-events": "read"} | BERNSTEIN_AUTOSYNC_TOKEN, GITHUB_TOKEN |
| .github/workflows/docs-requirements-staleness-weekly.yml | workflow: {"contents": "read"}<br>staleness: {"contents": "read", "issues": "write"} | GITHUB_TOKEN |
| .github/workflows/eval-weekly.yml | workflow: {"contents": "read"} | EVAL_ENABLED |
| .github/workflows/feature-matrix-drift.yml | workflow: {"contents": "read"}<br>matrix-rows: {"contents": "read"} | - |
| .github/workflows/hotfix-r-tracker.yml | track: {"contents": "read", "issues": "write", "pull-requests": "write"} | - |
| .github/workflows/install-smoke-rpm-nightly.yml | workflow: {"contents": "read"}<br>install-smoke-rpm-nightly: {"contents": "read"}<br>open-failure-issue: {"contents": "read", "issues": "write"} | GITHUB_TOKEN |
| .github/workflows/issue-shelf.yml | workflow: {"contents": "read", "issues": "write", "pull-requests": "read"} | GITHUB_TOKEN |
| .github/workflows/license-compliance.yml | workflow: {"contents": "read"}<br>license-check: {"contents": "read"} | - |
| .github/workflows/main-sha-marker.yml | - | - |
| .github/workflows/mutation-fixed.yml | workflow: {"contents": "read"}<br>mutate: {"contents": "read"} | - |
| .github/workflows/nightly-canary.yml | workflow: {"contents": "read"} | - |
| .github/workflows/nightly-deep-tests.yml | workflow: {"contents": "read"}<br>bandit-medium-and-high: {"contents": "read"}<br>crosshair-pure-fns: {"contents": "read"}<br>hypothesis-deep: {"contents": "read"}<br>mutmut-full: {"contents": "read"}<br>pip-audit-deep: {"contents": "read"}<br>schemathesis-deep: {"contents": "read"}<br>stress-leak-suite: {"contents": "read"}<br>unit-python-314: {"contents": "read"} | - |
| .github/workflows/nightly-drift-sweep.yml | workflow: {"contents": "read"}<br>sweep: {"contents": "write", "pull-requests": "write"} | BERNSTEIN_AUTOSYNC_TOKEN, GITHUB_TOKEN |
| .github/workflows/pentest.yml | workflow: {"contents": "read"} | - |
| .github/workflows/post-ci-dispatcher.yml | auto-heal: {"actions": "read", "attestations": "write", "contents": "write", "id-token": "write", "pull-requests": "write"}<br>auto-release: {"actions": "write", "contents": "write", "issues": "write"}<br>bisect-on-red: {"contents": "read", "issues": "write", "pull-requests": "write"}<br>meta: {"contents": "read", "pull-requests": "read"} | BERNSTEIN_AUTOSYNC_TOKEN |
| .github/workflows/pr-labels.yml | workflow: {"contents": "read"}<br>label: {"contents": "read", "issues": "write", "pull-requests": "write"} | - |
| .github/workflows/pr-observability-summary.yml | workflow: {"contents": "read"}<br>summary: {"checks": "read", "contents": "read", "pull-requests": "read", "security-events": "read"} | - |
| .github/workflows/pr-policy.yml | workflow: {"contents": "read"}<br>autosync: {"contents": "read"}<br>pr-policy: {"actions": "read", "contents": "read", "issues": "read", "pull-requests": "read"} | - |
| .github/workflows/pr-publish.yml | autosync: {"contents": "read", "pull-requests": "read"}<br>comment: {"pull-requests": "write"}<br>prepare: {"actions": "read", "contents": "read", "pull-requests": "read"}<br>verify-autosync: {"contents": "read"} | BERNSTEIN_AUTOSYNC_TOKEN |
| .github/workflows/pr-queue-hygiene.yml | workflow: {"contents": "read"}<br>hygiene: {"contents": "read", "issues": "write", "pull-requests": "write"} | GITHUB_TOKEN |
| .github/workflows/project-pulse.yml | pulse: {"contents": "write", "issues": "write", "pull-requests": "read"} | - |
| .github/workflows/publish-docker.yml | publish: {"attestations": "write", "contents": "read", "id-token": "write", "packages": "write"}<br>request-registry-listing: {"actions": "write"}<br>trusted-source: {"contents": "read"} | GITHUB_TOKEN |
| .github/workflows/publish-extension.yml | workflow: {"contents": "read"}<br>publish: {"contents": "read"}<br>trusted-source: {"contents": "read"} | OPEN_VSX_TOKEN, VS_MARKETPLACE_TOKEN |
| .github/workflows/publish-homebrew.yml | workflow: {"contents": "read"}<br>trusted-source: {"contents": "read"}<br>update-formula: {"contents": "read"} | HOMEBREW_TAP_TOKEN |
| .github/workflows/publish.yml | build: {"contents": "read"}<br>dispatch-homebrew: {"actions": "write"}<br>github-release: {"actions": "write", "attestations": "write", "contents": "write", "id-token": "write"}<br>protocol-gate: {"contents": "read"}<br>publish: {"attestations": "write", "contents": "read", "id-token": "write"}<br>publish-copr: {"contents": "read"}<br>publish-mcp-registry: {"contents": "read", "id-token": "write"}<br>publish-npm: {"contents": "read", "id-token": "write"}<br>registry-readiness: {"contents": "read"}<br>rpm-install-smoke: {"contents": "read"}<br>test: {"contents": "read"}<br>trusted-rpm-source: {"contents": "read"}<br>trusted-source: {"contents": "read"}<br>version-check: {"contents": "read"} | COPR_CONFIG, GITHUB_TOKEN |
| .github/workflows/quorum-rerun.yml | workflow: {"contents": "read"}<br>rerun: {"actions": "write", "contents": "read", "pull-requests": "write"} | GITHUB_TOKEN |
| .github/workflows/quorum.yml | workflow: {"contents": "read"}<br>quorum: {"contents": "read", "pull-requests": "read"} | GITHUB_TOKEN |
| .github/workflows/reconcile-release.yml | environment-waits: {"actions": "read", "contents": "read", "deployments": "read", "issues": "write"}<br>reconcile: {"contents": "read", "issues": "write"} | - |
| .github/workflows/release-major-minor.yml | workflow: {"contents": "read"}<br>carry-preview: {"actions": "read", "checks": "read", "contents": "read"}<br>release: {"actions": "read", "checks": "read", "contents": "write", "pull-requests": "write"} | BERNSTEIN_AUTOSYNC_TOKEN, GITHUB_TOKEN |
| .github/workflows/rendering-lane.yml | workflow: {"contents": "read"} | - |
| .github/workflows/required-check-canary.yml | verify: {"contents": "read"} | - |
| .github/workflows/runner-canary.yml | - | - |
| .github/workflows/sbom.yml | workflow: {"contents": "read"}<br>sbom: {"contents": "write"}<br>trusted-source: {"contents": "read"} | - |
| .github/workflows/scorecard.yml | workflow: {"contents": "read"}<br>analysis: {"actions": "read", "contents": "read", "id-token": "write", "security-events": "write"}<br>upload: {"contents": "read", "security-events": "write"} | - |
| .github/workflows/security-control-reachability.yml | workflow: {"contents": "read"} | - |
| .github/workflows/soc2-evidence-weekly.yml | workflow: {"contents": "read"} | SOC2_EVIDENCE_ENABLED, SOC2_EVIDENCE_SINK |
| .github/workflows/spa-bundle-freshness.yml | workflow: {"contents": "read"}<br>rebuild: {"contents": "read"} | - |
| .github/workflows/spiffe-extra-e2e.yml | workflow: {"contents": "read"} | - |
| .github/workflows/stale.yml | workflow: {"contents": "read"}<br>stale: {"contents": "read", "issues": "write", "pull-requests": "write"} | - |
| .github/workflows/static-analysis-extended.yml | workflow: {"contents": "read"}<br>perflint: {"contents": "read", "security-events": "write"}<br>refurb: {"contents": "read", "security-events": "write"}<br>semgrep: {"contents": "read", "security-events": "write"}<br>trivy-iac: {"contents": "read", "security-events": "write"}<br>vulture: {"contents": "read", "security-events": "write"} | - |
| .github/workflows/trace-conformance.yml | workflow: {"contents": "read"} | - |
| .github/workflows/trivy-fs.yml | workflow: {"contents": "read"}<br>trivy-fs: {"contents": "read", "security-events": "write"} | - |
| .github/workflows/trufflehog.yml | workflow: {"contents": "read"}<br>trufflehog: {"contents": "read", "pull-requests": "read"} | - |
| .github/workflows/trunk-health-slo.yml | compute: {"actions": "read", "issues": "write"} | - |
| .github/workflows/typecheck-ts.yml | workflow: {"contents": "read"}<br>typecheck: {"contents": "read"} | - |
| .github/workflows/verify-trusted-main-ref.yml | workflow: {"contents": "read"}<br>verify: {"contents": "read"} | - |
| .github/workflows/volunteer-verify.yml | verify: {"checks": "write", "contents": "read", "pull-requests": "read"} | GITHUB_TOKEN |
| .github/workflows/webui-regression.yml | workflow: {"contents": "read"}<br>test: {"contents": "read"} | - |
| .github/workflows/webui-render-recapture.yml | workflow: {"contents": "read"}<br>recapture: {"contents": "read"} | - |
| .github/workflows/zizmor.yml | workflow: {"contents": "read"}<br>zizmor: {"actions": "read", "contents": "read", "security-events": "write"} | - |

## Cross-Workflow Calls

| Caller workflow | Reusable workflow calls |
| --- | --- |
| .github/workflows/cluster-tunnel-e2e.yml | trusted-source -> $/.github/workflows/verify-trusted-main-ref.yml (needs: -) |
| .github/workflows/post-ci-dispatcher.yml | auto-heal -> ./.github/workflows/auto-heal.yml (needs: meta)<br>auto-release -> ./.github/workflows/auto-release.yml (needs: meta)<br>bisect-on-red -> ./.github/workflows/bisect-on-red.yml (needs: meta) |
| .github/workflows/publish-docker.yml | trusted-source -> $/.github/workflows/verify-trusted-main-ref.yml (needs: -) |
| .github/workflows/publish-extension.yml | trusted-source -> $/.github/workflows/verify-trusted-main-ref.yml (needs: -) |
| .github/workflows/publish-homebrew.yml | trusted-source -> $/.github/workflows/verify-trusted-main-ref.yml (needs: -) |
| .github/workflows/publish.yml | trusted-rpm-source -> $/.github/workflows/verify-trusted-main-ref.yml (needs: -)<br>trusted-source -> $/.github/workflows/verify-trusted-main-ref.yml (needs: -) |
| .github/workflows/sbom.yml | trusted-source -> $/.github/workflows/verify-trusted-main-ref.yml (needs: -) |

## Artifact Hand-Offs

| Workflow | Artifact steps |
| --- | --- |
| .github/workflows/adapter-conformance-canary.yml | canary: upload adapter-canary-receipts |
| .github/workflows/adapter-contract-drift.yml | aggregate: download -<br>check: upload drift-${{ matrix.adapter }} |
| .github/workflows/bernstein-issues-decompose.yml | decompose: download issue-decompose-plan-${{ github.event.issue.number }}<br>plan: upload issue-decompose-plan-${{ github.event.issue.number }} |
| .github/workflows/ci.yml | coverage-report: download -<br>coverage-report: upload coverage-report<br>diff-coverage: download coverage-report<br>dist-size: upload install-smoke-wheel<br>install-smoke-pipx: download install-smoke-wheel<br>install-smoke-uv: download install-smoke-wheel<br>plan-affected-tests: upload affected-test-plan-${{ github.run_id }}<br>test: download affected-test-plan-${{ github.run_id }}<br>test: upload coverage-data-${{ matrix.shard }}<br>test-macos: download affected-test-plan-${{ github.run_id }} |
| .github/workflows/cifuzz-weekly.yml | cifuzz: upload cifuzz-artifacts-address |
| .github/workflows/cluster-e2e.yml | cluster-e2e: upload cluster-e2e-logs |
| .github/workflows/cluster-tunnel-e2e.yml | cluster-tunnel-e2e: upload cluster-tunnel-e2e-logs |
| .github/workflows/contributor-recognition.yml | render: upload contributor-recognition |
| .github/workflows/coverage-ratchet.yml | ratchet: download coverage-report |
| .github/workflows/docs-drift.yml | drift-check: upload docs-drift-report<br>drift-publish: download docs-drift-report |
| .github/workflows/eval-weekly.yml | bench: upload eval-weekly-${{ github.run_id }}<br>smoke: upload eval-weekly-smoke |
| .github/workflows/license-compliance.yml | license-check: upload license-report |
| .github/workflows/mutation-fixed.yml | mutate: upload mutation-${{ matrix.module }} |
| .github/workflows/nightly-deep-tests.yml | bandit-medium-and-high: upload nightly-bandit-results<br>mutmut-full: upload nightly-mutmut-results |
| .github/workflows/pentest.yml | pentest: upload pentest-results-${{ github.run_number }} |
| .github/workflows/pr-observability-summary.yml | summary: upload pr-observations-${{ github.run_attempt }} |
| .github/workflows/pr-policy.yml | autosync: upload pr-autosync-${{ github.run_attempt }} |
| .github/workflows/project-pulse.yml | pulse: upload project-pulse |
| .github/workflows/publish.yml | build: upload dist<br>github-release: download dist<br>publish: download dist<br>publish-mcp-registry: upload docker-mcp-catalog-rendered |
| .github/workflows/sbom.yml | sbom: upload sbom |
| .github/workflows/scorecard.yml | analysis: upload scorecard-results<br>upload: download scorecard-results |
| .github/workflows/soc2-evidence-weekly.yml | pack: upload soc2-evidence-${{ github.run_id }} |
| .github/workflows/static-analysis-extended.yml | perflint: upload perflint-sarif<br>refurb: upload refurb-sarif<br>semgrep: upload semgrep-sarif<br>trivy-iac: upload trivy-iac-sarif<br>vulture: upload vulture-sarif |
| .github/workflows/trace-conformance.yml | trace-tests: upload trace-conformance-report |
| .github/workflows/trivy-fs.yml | trivy-fs: upload trivy-fs-sarif |
| .github/workflows/webui-render-recapture.yml | recapture: upload webui-renders-recaptured |
