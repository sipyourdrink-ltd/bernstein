# Security operations

Operator-facing runbook for security posture signals. See also
[security-and-identity.md](security-and-identity.md) for the runtime
security and identity stack.

## Caller-less modules under `core/security/`

A module under `src/bernstein/core/security/` with no runtime caller is a
**defect**, not a staging area. A green unit suite without an import edge
from a command, route, or other reachable package reads as a working
feature, gets extended and reviewed, and CI pays for a suite that
protects nothing.

The shrink-only guard is `tests/unit/test_orphan_security_modules.py`
(#5505, following the `core/tokens/` pattern). Every entry on its
`KNOWN_ORPHAN_REASONS` map must carry a machine-checkable reason:

- `#NNNN` (optionally comma-separated) — the issue that schedules wiring
  or deletion; or
- `remove-by:YYYY-MM-DD` — a dated removal schedule. An elapsed date
  without striking the entry fails CI, so the schedule cannot become a
  freezer.

Do not add a security module without a caller. Do not land a caller-less
module onto the known-orphans list without one of those reasons. Wiring
or deleting a listed module strikes its entry in the same pull request.

## OSSF Scorecard

Weekly Scorecard runs via `.github/workflows/scorecard.yml`. Results are
uploaded to GitHub Code Scanning. Per-signal triage decisions live in
issue #1482.

### Hash-pinned installs

`pip install` outside a lockfile goes through a hashed requirements file:

| Install | Hashed source | Refresh |
|---|---|---|
| hatchling in `Dockerfile`, `docker/demo/`, `docker/volunteer-hub/` | `docker/requirements-build.txt` | `uv pip compile --generate-hashes --universal --python-version 3.13 docker/requirements-build.in -o docker/requirements-build.txt` |
| pipx in `adapter-contract-drift.yml` | `.github/requirements/pipx-requirements.txt` | `uv pip compile --generate-hashes --universal --python-version 3.12 .github/requirements/pipx-requirements.in -o .github/requirements/pipx-requirements.txt` |
| wheel dependencies in `spiffe-extra-e2e.yml` | `uv export --frozen` from `uv.lock` at run time | follows `uv.lock` |

The npm rows of `adapter-contract-drift.yml` use `npm ci` with the SHA-512
integrities in `.github/adapter-clis/package-lock.json`. Each row runs install
hooks for its selected CLI and dependencies. The pipx bootstrap is hash-pinned.
Pipx resolves each adapter's contract spec, which may omit a version.
See the [adapter contract guide](../contributing/adapter-contracts.md) when updating a CLI.

## CII Best Practices badge (operator pickup)

The CII Best Practices badge cannot be obtained programmatically. An
operator with a verifiable email address must register the project.

### Registration checklist

1. Sign in at https://www.bestpractices.dev with a GitHub or email
   identity owned by a maintainer.
2. Add a new project. Fields:
   - **Repository URL:** `https://github.com/sipyourdrink-ltd/bernstein`
   - **Project home page:** `https://bernstein.run`
   - **License:** Apache-2.0 (see `LICENSE`)
   - **Primary language:** Python
3. Complete the passing-level self-assessment questionnaire. The
   cross-walk below maps each criterion to existing controls so the
   answers are mechanical.
4. Copy the assigned project ID (a numeric string) from the project
   page URL.
5. Add the bestpractices.dev badge with the assigned project ID to
   `README.md` (alongside the existing badges at the top of the file).

### Self-assessment cross-walk

Mapping of the Passing-tier criteria most reviewers ask about to
existing artefacts in this repository.

| Criterion | Where it is satisfied |
|-----------|------------------------|
| Public source code repository with version control | `https://github.com/sipyourdrink-ltd/bernstein` (git, public). |
| Project website and discussion channel | `https://bernstein.run`, GitHub Issues, GitHub Discussions. |
| Documented contribution process | `CONTRIBUTING.md`. |
| OSI-approved license, license file present | `LICENSE` (Apache-2.0). |
| Documented build instructions | [Install and run](https://github.com/sipyourdrink-ltd/bernstein/blob/main/README.md#install-and-run) and `docs/getting-started/install.md`. |
| Cryptographically signed releases | Tag-based `.github/workflows/auto-release.yml` hands off to `publish.yml` (Sigstore build-provenance attestation) + signed PyPI uploads; `SECURITY.md`. |
| Vulnerability reporting process | `SECURITY.md`. |
| Documented secure development knowledge for at least one committer | `docs/operations/security-and-identity.md`; CONTRIBUTING checklist. |
| Public bug tracker | GitHub Issues. |
| Test suite invocable with a documented command | `pytest`; `AGENTS.md` "Build & test" block. |
| Static analysis (SAST) in CI | CodeQL (`.github/workflows/codeql.yml`); Bandit and Semgrep jobs in `.github/workflows/ci.yml`; `.github/workflows/static-analysis-extended.yml`. |
| Dynamic analysis / fuzzing | Hypothesis property tests in `tests/`; ClusterFuzzLite at `.clusterfuzzlite/` + `.github/workflows/cifuzz-weekly.yml`. |
| Dependency vulnerability scanning | Dependabot, OSV via Scorecard, `.github/workflows/dependency-review.yml`. |
| Cryptographic primitives are well-known | HMAC-SHA256, Ed25519/EdDSA, JWS detached. See module map in `CLAUDE.md` under `src/bernstein/core/security/`. |

### Re-evaluation cadence

Re-run Scorecard after the badge lands in `README.md` to confirm the
CIIBestPracticesID signal flips from 0 to a positive score.

## Fuzzing harness (OSSF-recognized)

ClusterFuzzLite gives OSSF Scorecard a signal it recognizes. Files:

- `.clusterfuzzlite/project.yaml` -- language / engine / sanitizer.
- `.clusterfuzzlite/Dockerfile` -- builder image (pinned by digest).
- `.clusterfuzzlite/build.sh` -- atheris harness compilation. Installs
  PyYAML via `pip3 install --require-hashes -r requirements.txt` to
  satisfy Scorecard `PinnedDependenciesID`.
- `.clusterfuzzlite/requirements.txt` -- hash-pinned PyYAML for the
  build step.
- `.clusterfuzzlite/fuzz_seed_parser.py` -- minimal entry point against
  `yaml.safe_load`, the parser primitive that
  `bernstein.core.config.seed_parser` sits on top of. The OSS-Fuzz
  base-builder-python image ships Python 3.11 and bernstein requires
  3.12+, so the harness targets the underlying YAML primitive instead of
  importing the full package.
- `.github/workflows/cifuzz-weekly.yml` -- weekly batch run via
  `google/clusterfuzzlite/actions/run_fuzzers` (SHA-pinned). Job-level
  token permissions are kept read-only (Scorecard `TokenPermissionsID`);
  SARIF upload is intentionally disabled so the elevated
  `security-events: write` scope is not needed. Crash artefacts are
  surfaced via `actions/upload-artifact`.

The Hypothesis property-test suite remains the primary fuzzing surface
for real bug detection. ClusterFuzzLite is signal-only here -- it
exists so Scorecard's `Fuzzing` check finds something it understands.

## MaintainedID 90-day self-resolve

Scorecard's `MaintainedID` returns 0 for any repo younger than 90 days.
The repository has now passed the 90-day threshold, so the signal has
self-resolved. Issue #1482 tracked the checkpoint and is closed; the
one-shot re-check workflow that watched for the threshold has been
removed now that it has served its purpose.
