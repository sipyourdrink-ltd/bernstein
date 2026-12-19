---
search:
  boost: 2
---

# Install Bernstein

**What this page does**: Gets Bernstein installed on your machine, then verifies it runs.
**Time**: ~2 minutes (the install) + ~30 seconds (the check).

When you're done, `bernstein --version` will print a version number and you'll be ready
to follow the [first-run walkthrough](first-run.md).

---

## Requirements

- **Python 3.12 or later**. Check with `python3 --version` or `py -3 --version` on Windows.
- **Git** (any recent version). Bernstein uses git worktrees to isolate agents.
- **macOS, Linux, or Windows**.

You can install Bernstein and [try the local demo](first-run.md#try-the-demo-first-no-api-key-needed)
without a provider account or API key. To work in your own repository, the
[first-run walkthrough](first-run.md) uses a CLI coding agent authenticated
with an eligible account or a provider API key.

### Supported platforms

| Platform | Status | Process management |
|----------|--------|--------------------|
| Linux | Supported | POSIX process groups; graceful stop with force-kill escalation |
| macOS | Supported | POSIX process groups; graceful stop with force-kill escalation |
| Windows | Supported | Native process-tree termination (no POSIX signals required); `.cmd`/`.bat` adapter shims resolved automatically |

Windows notes:

- Worktree directory sharing via symlinks (`node_modules`, `.venv`) requires
  Developer Mode or Administrator privileges; without it, agents fall back to
  per-worktree installs.
- Deep worktree paths are handled with extended-length path support; no
  registry changes are needed.
- Forced agent stops are recorded in the audit chain with the same receipt
  format on every platform, so run histories verify identically across
  mixed-OS teams.

---

## Recommended: `uv tool install`

`uv` installs Bernstein into an isolated tool environment. The second command
prints the installed version.

```bash
uv tool install bernstein
bernstein --version
```

If you need `uv`, run the installer for your shell first, then retry the commands above.

=== "macOS / Linux"

    ```bash
    curl -LsSf https://astral.sh/uv/install.sh | sh
    ```

=== "Windows PowerShell"

    ```powershell
    irm https://astral.sh/uv/install.ps1 | iex
    ```

---

## Other install methods

=== "pipx"

    ```bash
    pipx install bernstein
    ```

=== "pip"

    Activate a virtual environment first.

    ```bash
    pip install bernstein
    ```

=== "Homebrew (macOS / Linux)"

    ```bash
    brew install chernistry/tap/bernstein
    ```

    The formula builds its own virtualenv and resolves the runtime closure from
    wheels, so the install takes a couple of minutes and compiles nothing.

=== "Fedora / RHEL (dnf)"

    The `alexchernysh/bernstein` Copr project builds RPMs for Fedora and EPEL.
    Follow the [dnf instructions](install-linux.md#fedora-rhel-via-copr).
    If no package is available for your release and architecture, use
    `uv tool install bernstein` or `pipx install bernstein`.

=== "Debian / Ubuntu"

    There is no APT repository. On Debian/Ubuntu, install with pip/uv/pipx or
    Docker - see the [Linux install guide](install-linux.md).

=== "Docker"

    Check the CLI inside the image without mounting a project.

    ```bash
    docker run --rm ghcr.io/sipyourdrink-ltd/bernstein --version
    ```

    For a project run, [choose a working branch and configure a worker](first-run.md).
    Make the worker available inside the container and mount your repository at
    `/workspace` and its `.sdd` directory at `/workspace/.sdd`.

    The explicit `.sdd` mount keeps run state in your project directory. On
    images up to 3.14.159 it is **required**: without it the container creates
    a root-owned volume at `/workspace/.sdd` and the run fails with
    `Permission denied`.

=== "From source"

    ```bash
    git clone https://github.com/sipyourdrink-ltd/bernstein
    cd bernstein
    uv venv && uv pip install -e .
    source .venv/bin/activate
    bernstein --version
    ```

    For a development install (tests, linters, the `.[dev]` extras - which
    need a C toolchain) see
    [CONTRIBUTING.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CONTRIBUTING.md).

=== "Dev container"

    The repo ships a `.devcontainer/` (Python 3.13, uv, port 8052 forwarded)
    for GitHub Codespaces / VS Code Dev Containers. It is aimed at working
    **on** Bernstein itself; to use Bernstein in your own project, pick one of
    the other methods.

---

## Run without installing

- `uvx bernstein` - downloads the latest release into a temporary environment
  and runs it. Needs [`uv`](https://docs.astral.sh/uv/).
- `npx bernstein-orchestrator` - Node wrapper for the Python CLI. It looks for
  `pipx`, then `uvx`, then a Python interpreter with Bernstein already installed.
  Run `npx bernstein-orchestrator --version` to check the CLI version it launches.

---

## One-liner installers

On a machine that already has Python 3.12+, the install scripts set up pipx and
Bernstein in one step. They **check** for Python 3.12+ and stop with an error if
it is missing - they do not install Python itself.

=== "macOS / Linux"

    ```bash
    curl -fsSL https://bernstein.run/install.sh | sh
    ```

=== "Windows PowerShell"

    ```powershell
    irm https://bernstein.run/install.ps1 | iex
    ```

Script source: [install.sh](https://github.com/sipyourdrink-ltd/bernstein/blob/main/scripts/install.sh)
· [install.ps1](https://github.com/sipyourdrink-ltd/bernstein/blob/main/scripts/install.ps1).

---

## Optional extras

The base install stays small. Pull in provider SDKs only when you need them:

| Extra | Enables |
|-------|---------|
| `bernstein[openai]` | OpenAI Agents SDK v2 adapter |
| `bernstein[docker]` | Docker sandbox backend |
| `bernstein[e2b]`    | [E2B](https://e2b.dev) microVM sandbox |
| `bernstein[modal]`  | [Modal](https://modal.com) serverless containers |
| `bernstein[s3]`     | S3 artifact sink |
| `bernstein[gcs]`    | Google Cloud Storage artifact sink |
| `bernstein[azure]`  | Azure Blob artifact sink |
| `bernstein[r2]`     | Cloudflare R2 artifact sink |
| `bernstein[grpc]`   | gRPC bridge |
| `bernstein[k8s]`    | Kubernetes integrations |

Combine extras with brackets: `pip install 'bernstein[openai,docker,s3]'`.

## Editor extensions

- [VS Marketplace](https://marketplace.visualstudio.com/items?itemName=alex-chernysh.bernstein)
- [Open VSX](https://open-vsx.org/extension/alex-chernysh/bernstein)

---

## Verify it worked

```bash
bernstein --version
```

If you see a version number, the CLI is installed. For a project run, check
your setup inside the repository.

```bash
bernstein doctor
```

`doctor` checks your setup end to end: installed agent CLIs (adapters), API keys,
port availability, the `.sdd` workspace, and supporting tools.

Before you configure a workspace and sign in to a worker, `doctor` can exit
with code 1 and show red rows for adapters, authentication and **Ready to run**.
Follow the [first-run walkthrough](first-run.md) for your chosen worker.
Unused adapters can still show warnings.

> **`command not found: bernstein`**
> Your tool bin directory is not on `$PATH`. Add it:
>
> - `uv` / `pipx`: `export PATH="$HOME/.local/bin:$PATH"` (and add to `~/.zshrc` / `~/.bashrc`)
> - Windows: re-open PowerShell after install - pipx adds the path on first run.
> - macOS Homebrew: run `brew doctor` and follow the PATH advice.

---

## Next

Run [`bernstein demo`](first-run.md#try-the-demo-first-no-api-key-needed) to see
mock agents fix four bugs in a temporary Flask project. A successful run
shows **Bugs fixed** with **4 / 4** and exits with code 0.

For a task in your own repository, follow **[First run](first-run.md)**.

If you want a coding assistant to guide your setup, use the
[installation prompt](https://bernstein.run/#quick-install). We recommend Claude Code.
You can also use another coding assistant.

For platform-specific notes, see also:

- [Linux install (COPR / Homebrew / pip / Docker)](install-linux.md)
