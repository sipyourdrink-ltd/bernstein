# Bernstein extension release kit

Both registries already carry `alex-chernysh.bernstein` 0.2.1.
[Installation evidence](../../docs/integrations/host-evidence.md) covers
the existing listings. A new release needs its own decision and version.

**Hold publication.** The [manifest](package.json) declares Apache-2.0
while the [packaged license](LICENSE) says MIT. Ask the rights holder
to resolve the discrepancy before approving either listing. Do not infer
permission from the repository license. Use only the existing authorized
publisher accounts. Do not create replacement accounts or namespaces.

## Proposed listing for both stores

**Bernstein for VS Code**

Monitor a Bernstein coordinator from the sidebar. Review tasks, agent
activity, output, budget alerts and costs. Refresh the dashboard from
the command palette. Task approval, rejection, cancellation and agent
termination change coordinator state. Use these commands only with
authorization.

**Access and privacy.** On activation the extension requests dashboard
data and an event stream from the configured API. The default destination
is loopback. A configured bearer token goes to that server. Costs, task
details and agent output can appear in the editor. Start opens a terminal
and runs `bernstein run`. Use a read-only coordinator for monitoring.
Do not include tokens or private task output in support reports.

[Support](https://github.com/sipyourdrink-ltd/bernstein/issues) ·
[Setup and removal](README.md) · [Changelog](CHANGELOG.md) ·
[Icon](media/bernstein-icon.png) · [Sidebar](media/screenshots/sidebar.png) ·
[Dashboard](media/screenshots/dashboard.png) ·
[Commands](media/screenshots/command-palette.png)

Review the existing images against the release candidate using synthetic
data. Replace stale screenshots and obtain sign-off on the final assets,
text, license, privacy disclosure, permissions and target stores.

## Per-store handoff

| Target | Existing listing | Publisher check before submission |
| --- | --- | --- |
| [Visual Studio Marketplace](https://code.visualstudio.com/api/working-with-extensions/publishing-extension) | [alex-chernysh.bernstein](https://marketplace.visualstudio.com/items?itemName=alex-chernysh.bernstein) | Confirm the release owner has publish rights for the existing publisher and approval for this VSIX. |
| [Open VSX](https://github.com/eclipse/openvsx/wiki/Publishing-Extensions) | [alex-chernysh/bernstein](https://open-vsx.org/extension/alex-chernysh/bernstein) | Confirm namespace authorization and the applicable publisher agreement independently. |

For each store record one accountable maintainer, the approved digest,
submission ID, acceptance, public resolution, independently installed
version and runtime hash. An existing listing does not identify the
maintainer authorized for the next release.

## Build, update and rollback

1. Choose a new extension version. Update package.json, package-lock.json
   and CHANGELOG.md together. The core version is independent.
2. From packages/vscode in a clean checkout run

   ```sh
   npm ci
   npm run lint
   npm test -- --runInBand
   export TZ=UTC
   SOURCE_DATE_EPOCH=$(git log -1 --format=%ct)
   export SOURCE_DATE_EPOCH
   npm run package
   sha256sum ./*.vsix
   ```

3. Rebuild with the same OS, Node, npm, lockfile and commit. Compare bytes
   and inspect the VSIX contents. Run the isolated profile checks before
   approving the package. Preserve the prior approved VSIX and hash.
4. The [publish workflow](../../.github/workflows/publish-extension.yml)
   can target **both** registries on an `ext-v*` tag or manual dispatch.
   Check the active destinations and approvals before triggering it.
   A skipped duplicate or missing store credential is no acceptance receipt.
5. Repeat installation from each public store. On failure pause rollout,
   uninstall the affected version, install the saved approved VSIX in the
   affected profile and verify its version. Ship a corrected version through
   the same review process. Preserve coordinator data and unrelated settings.
