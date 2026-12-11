"""The dashboard's colour tokens stay bound to the vendored studio tokens.

``web/src/index.css`` keeps shadcn-style HSL triples because components
compose them as ``hsl(var(--token) / alpha)``. Each triple that stands for a
studio token names it in a trailing comment (``/* --syd-ink #1F242B */``).
These tests hold both halves of that comment to the truth: the named token
must have that hex value in ``web/src/styles/syd-tokens.css`` (vendored from
``sipyourdrink-ltd/design`` and pinned in ``design.lock.json``) for the same
theme, and the triple must convert back to it. A design refresh that moves a
token then fails here until the dashboard follows.

The offline design-lock check runs here too, so a vendored file edited by
hand, or an emoji in the UI source, fails the ordinary test run rather than
only the next sync.
"""

from __future__ import annotations

import colorsys
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
INDEX_CSS = REPO_ROOT / "web" / "src" / "index.css"
SYD_TOKENS_CSS = REPO_ROOT / "web" / "src" / "styles" / "syd-tokens.css"

_DECL = re.compile(
    r"(--[a-z0-9-]+)\s*:\s*([0-9.]+)\s+([0-9.]+)%\s+([0-9.]+)%\s*;\s*/\*\s*(--syd-[a-z-]+)\s+(#[0-9A-Fa-f]{6})\s*\*/"
)
_HEX_DECL = re.compile(r"(--syd-[a-z0-9-]+)\s*:\s*(#[0-9A-Fa-f]{6})\s*;")


def _block(css: str, selector: str) -> str:
    """Body of the first rule whose selector is exactly *selector*."""
    match = re.search(r"(?:^|\n)\s*" + re.escape(selector) + r"\s*\{([^}]*)\}", css)
    assert match, f"no {selector!r} rule"
    return match.group(1)


def _syd_palette(theme: str) -> dict[str, str]:
    css = SYD_TOKENS_CSS.read_text(encoding="utf-8")
    palette = dict(_HEX_DECL.findall(_block(css, ":root")))
    if theme == "dark":
        palette.update(_HEX_DECL.findall(_block(css, ':root[data-theme="dark"]')))
    return {name: value.upper() for name, value in palette.items()}


def _bindings(theme: str) -> list[tuple[str, str, str, str]]:
    css = INDEX_CSS.read_text(encoding="utf-8")
    body = _block(css, ":root" if theme == "light" else ".dark")
    return [(name, f"{h} {s}% {l}%", syd, hex_.upper()) for name, h, s, l, syd, hex_ in _DECL.findall(body)]


def _hsl_to_hex(triple: str) -> str:
    h, s, l = (float(part.rstrip("%")) for part in triple.split())
    r, g, b = colorsys.hls_to_rgb(h / 360, l / 100, s / 100)
    return "#" + "".join(f"{round(channel * 255):02X}" for channel in (r, g, b))


# The surfaces every screen draws on; a mapping that loses one of these has
# silently fallen back to a hand-picked value.
_REQUIRED = {"--background", "--foreground", "--card", "--muted-foreground", "--accent", "--border", "--ring"}


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_core_surfaces_are_bound_to_studio_tokens(theme: str) -> None:
    bound = {name for name, *_ in _bindings(theme)}
    assert bound >= _REQUIRED, f"unbound in {theme}: {sorted(_REQUIRED - bound)}"


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_bound_tokens_match_the_vendored_studio_values(theme: str) -> None:
    palette = _syd_palette(theme)
    for name, triple, syd, hex_ in _bindings(theme):
        assert syd in palette, f"{name} names {syd}, which syd-tokens.css does not declare"
        assert palette[syd] == hex_, f"{name}: comment says {syd} {hex_}, syd-tokens.css has {palette[syd]} ({theme})"
        assert _hsl_to_hex(triple) == hex_, f"{name}: {triple} renders {_hsl_to_hex(triple)}, not {syd} {hex_}"


def test_bernstein_accent_is_the_product_accent() -> None:
    """The accent is Bernstein's own text-strength accent in each theme."""
    light = {name: syd for name, _, syd, _ in _bindings("light")}
    dark = {name: syd for name, _, syd, _ in _bindings("dark")}
    assert light["--accent"] == "--syd-bernstein-text-light"
    assert dark["--accent"] == "--syd-bernstein-text-dark"


def test_design_lock_check_passes_offline() -> None:
    result = subprocess.run(
        [sys.executable, "-I", str(REPO_ROOT / "tools" / "sync_design.py"), "--check"],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO_ROOT,
    )
    assert result.returncode == 0, result.stdout + result.stderr
