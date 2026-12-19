# Vendored webfonts

The dashboard's two typefaces are committed here rather than fetched at view
time. Declarations live in [`../index.css`](../index.css); Vite fingerprints
these files into `src/bernstein/gui/static/assets/`, which the wheel already
ships (`artifacts` in `pyproject.toml`).

The families are the studio design system's UI and code faces
(`--syd-font-sans`, `--syd-font-mono` in
[`../styles/syd-tokens.css`](../styles/syd-tokens.css)).

## Why they are committed

A CSS `@import` of the Google Fonts stylesheet blocks its own stylesheet from
finishing, and that stylesheet blocks the `<script type="module">` after it. On
a host with no route to `fonts.googleapis.com` the page commits,
`document.readyState` stays `interactive`, `DOMContentLoaded` never fires and
`#root` stays empty. The failure is a blank dashboard, not a substituted
typeface, so the `system-ui` fallback in the font stack never gets to help.

Two further reasons, the same ones that strip the CDN webfont from
`docs/assets/tui-live.svg` — see
[`docs/contributing/render-freshness.md`](../../../docs/contributing/render-freshness.md):
this project ships an air-gap profile (`.github/workflows/airgap-e2e.yml`), and
an operator opening the dashboard would otherwise announce themselves to a
third party on every view.

`tests/unit/test_webui_no_external_assets.py` fails if an external host comes
back into the shipped CSS, and if a `url()` in it stops resolving to a file
that is actually in the bundle.

## What is here

Both families are **variable** fonts: one file covers every weight the UI asks
for, so this is three files rather than eight static instances.

Inter ships the `latin` subset only; text outside it — accented Central
European letters, Cyrillic, Greek, Vietnamese — falls back to `system-ui`,
which is a font mismatch in a task title, not a broken page. JetBrains Mono
ships `latin` and `latin-ext`.

| File | Family | Weights | Subset | Bytes | sha256 |
|---|---|---|---|---|---|
| `inter-latin-wght-normal.woff2` | Inter | 100–900 | latin | 48,256 | `3100e775e8616cd2611beecfa23a4263d7037586789b43f035236a2e6fbd4c62` |
| `jetbrains-mono-v24-latin.woff2` | JetBrains Mono | 400–600 | latin | 31,340 | `2c32b9b3ee358c119e210f6f5195f9bd34894d78a785ff2e95d60e718e400af4` |
| `jetbrains-mono-v24-latin-ext.woff2` | JetBrains Mono | 400–600 | latin-ext | 11,596 | `9c38cb2d0d2d93c1ee6e21fa78db76f13ea7e15e15cc64214c7ca89b6aaa35c4` |

Total 91,192 bytes, served from the same origin as the rest of the bundle.

## Provenance

`inter-latin-wght-normal.woff2` is the Inter variable font (`wght` axis,
`latin` subset) byte-for-byte as the project website vendors it
(`sipyourdrink-ltd/bernstein-landing`, `lib/fonts/spines/`), so the dashboard
and the site render the same face. Its `unicode-range` in `../index.css` is the
standard `latin` range, identical to the one the JetBrains Mono `latin` face
uses.

The JetBrains Mono files were captured 2026-08-10 from the Google Fonts CSS API:

```
https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400..600&display=swap
```

requested with a Chrome user agent, since the API varies its response by
client. The `unicode-range` values in `../index.css` are copied verbatim from
that response.

| File | Upstream |
|---|---|
| `jetbrains-mono-v24-latin.woff2` | `https://fonts.gstatic.com/s/jetbrainsmono/v24/tDbv2o-flEEny0FZhsfKu5WU4zr3E_BX0PnT8RD8yKwBNntkaToggR7BYRbKPxDcwgknk-4.woff2` |
| `jetbrains-mono-v24-latin-ext.woff2` | `https://fonts.gstatic.com/s/jetbrainsmono/v24/tDbv2o-flEEny0FZhsfKu5WU4zr3E_BX0PnT8RD8yKwBNntkaToggR7BYRbKPx7cwgknk-6nFg.woff2` |

The `v24` in each JetBrains Mono filename is the upstream font version, so a
refresh lands as a new filename next to the old one rather than a silent byte
swap.

## Licence

Both families are under the SIL Open Font License 1.1 — see [`OFL.txt`](OFL.txt),
which carries both copyright notices. The OFL is a permissive font licence and
does not affect the Apache-2.0 grant over the rest of the project; it does
require the licence to travel with the font files, which is why `OFL.txt` sits
in this directory.
