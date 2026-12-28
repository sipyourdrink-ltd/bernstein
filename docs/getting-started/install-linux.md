# Installing Bernstein on Linux

Choose one install method. The [install guide](install.md) covers Python 3.12+,
Git and setting up `uv`.

---

## Recommended: pip / uv / pipx

Use `uv` to install Bernstein from PyPI in an isolated tool environment.

```bash
uv tool install bernstein
```

Alternatively, use `pipx install bernstein` for an isolated install or
`pip install bernstein` inside an activated virtual environment.

### Verify the installation

```bash
bernstein --version
```

---

## Debian / Ubuntu

There is no APT repository. Use `uv tool install bernstein` or `pipx install bernstein`
(both shown above), or run the Docker image described below.

---

## Fedora / RHEL via COPR

Check the [alexchernysh/bernstein Copr project](https://copr.fedorainfracloud.org/coprs/alexchernysh/bernstein/)
for your release and architecture. If your target is missing, use `uv` above.

```bash
sudo dnf copr enable alexchernysh/bernstein
sudo dnf install bernstein
bernstein --version
```

The RPM includes the application and its Python dependencies in a private
virtual environment. It needs no `pipx`, `uv` or runtime downloads from PyPI.
On RHEL 9 / EPEL 9 it pulls
`python3.12` from AppStream; other targets use the distribution `python3`.

---

## Homebrew (Linux or macOS)

```bash
brew install chernistry/tap/bernstein
```

Bernstein is not in `homebrew-core`; the tap is published from PyPI on each release.

---

## Docker

```bash
docker run --rm ghcr.io/sipyourdrink-ltd/bernstein --version
```

This checks the CLI inside the container. See the [install guide](install.md#other-install-methods)
for project mounts and worker setup.

---

## Other installation methods

| Method | Command |
|--------|---------|
| pipx   | `pipx install bernstein` |
| uv     | `uv tool install bernstein` |
| pip    | `pip install bernstein` |
| npm    | `npx bernstein-orchestrator` (requires Python 3.12+) |
| Docker | `docker run --rm ghcr.io/sipyourdrink-ltd/bernstein --version` |
