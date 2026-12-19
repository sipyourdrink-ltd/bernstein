# Remote quickstart (GitHub Codespaces)

The standard install paths (`pipx`, `uv`, `brew`, `docker`) all assume a
local terminal. If you do not have one to hand - reviewing on a phone,
sitting in a meeting on a borrowed laptop, or just curious without
committing to a local install - GitHub Codespaces provides a one-click
cloud sandbox that runs the project's devcontainer.

## Open the Codespace

1. Open **GitHub Codespaces** from the project README.
2. Wait for the container to build. The setup step installs the locked
   development dependencies and runs `uv run --locked bernstein --help`.
3. In the integrated terminal, switch to a working branch if the Codespace
   opened on the default branch, then initialize Bernstein.

   ```bash
   git switch -c bernstein/codespaces-first-run  # skip if already on a working branch
   uv run --locked bernstein init --remote
   ```

   Bernstein merges agent changes into the starting branch and refuses
   merge-capable runs from the default branch.
   The `--remote` flag tells `bernstein init` to skip local-binary
   checks (such as the `brew` adapter probe) that are not expected to
   succeed inside a fresh container. The flag is also auto-enabled when
   `CODESPACES=true` is present in the environment.

4. [Install Claude Code](https://code.claude.com/docs/en/setup) inside the
   Codespace and run `claude --version` to confirm it is on PATH.
   For API billing, add `ANTHROPIC_API_KEY` as a
   [Codespaces secret](https://docs.github.com/en/codespaces/managing-your-codespaces/managing-your-account-specific-secrets-for-github-codespaces).
   Restart the Codespace if you added the secret after opening it.
   You can also run `claude auth login` to sign in.
   Then run your first goal with that worker.

   ```bash
   uv run --locked bernstein --cli claude -g "list files in the repo and summarise the layout"
   ```

   To use a different worker, install it in the Codespace and pass its
   [adapter name](../adapters/index.md) to `--cli`.

## How the project recognises Codespaces

- `bernstein init --remote` short-circuits the local toolchain probe.
- `bernstein doctor --json` adds a `runtime` field with the value
  `codespace` when the process detects a Codespaces environment, and
  `local` otherwise. Use that field in your own scripts to decide which
  checks to enforce.
- The devcontainer sets `BERNSTEIN_REMOTE_QUICKSTART=1` so any other
  remote-container surface that follows the same convention is treated
  identically.

## Limitations

- The Codespaces session is yours, not a hosted Bernstein sandbox.
  You supply adapter API keys via your own Codespaces user secrets and
  are billed for compute by GitHub.
- A fresh container has no cached state. Plan-only or dry-run modes
  are a good way to confirm the setup before spending API budget.

## Going local later

When you are back at a real terminal, the standard local install paths
still apply:

```bash
pipx install bernstein
bernstein init
```

The two paths are interchangeable; the remote quickstart simply adds a
no-terminal entry point for users who would otherwise drop off at the
install step.
