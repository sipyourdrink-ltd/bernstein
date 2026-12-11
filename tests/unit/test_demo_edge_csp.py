"""The public demo edge allows exactly the inline scripts the demo serves.

``docker/demo-ui/demo.caddy`` sets a content security policy that permits two
inline scripts by hash: the web UI's theme bootstrap and the review-board
page. When either script changes the hash no longer matches, the browser
silently drops the script, and the page breaks only behind the edge. This
test fails first, in CI, instead.

If it fails, recompute the hashes (see ``docker/demo-ui/README.md``) and
update the ``Content-Security-Policy`` header in ``demo.caddy``.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import re
from pathlib import Path
from types import ModuleType

from bernstein.core.routes.review_board import _board_page_html

_REPO = Path(__file__).resolve().parents[2]
_EDGE = _REPO / "docker" / "demo-ui" / "demo.caddy"
_SPA_INDEX = _REPO / "src" / "bernstein" / "gui" / "static" / "index.html"
_CSP_HASH = re.compile(r"'(sha256-[A-Za-z0-9+/=]+)'")


def _load_csp_hashes() -> ModuleType:
    # The extractor is the script an operator runs to recompute the hashes, so
    # the test drives that code rather than a second copy of it.
    spec = importlib.util.spec_from_file_location("demo_csp_hashes", _REPO / "docker" / "demo-ui" / "csp_hashes.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_csp_hashes = _load_csp_hashes()


def _inline_script_hashes(html: str) -> set[str]:
    return {source.strip("'") for source in _csp_hashes.inline_script_hashes(html)}


def _hash(body: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode() + "'"


def test_edge_csp_hashes_match_the_inline_scripts_the_demo_serves() -> None:
    allowed = set(_CSP_HASH.findall(_EDGE.read_text(encoding="utf-8")))
    # The demo runs read-only, so the review-board page is the read-only variant.
    served = _inline_script_hashes(_SPA_INDEX.read_text(encoding="utf-8")) | _inline_script_hashes(
        _board_page_html(True)
    )

    assert served, "no inline scripts found; the extraction is stale"
    assert allowed == served, (
        "demo.caddy script-src hashes are out of date: "
        f"missing {sorted(served - allowed)}, stale {sorted(allowed - served)}"
    )


def test_extractor_hashes_the_exact_text_of_each_inline_script() -> None:
    body = "\n  window.x = 1 < 2 && 'a' > 'b';\n"
    assert _csp_hashes.inline_script_hashes(f"<html><script>{body}</script></html>") == [_hash(body)]


def test_extractor_ignores_case_in_tag_and_attribute_names() -> None:
    page = '<SCRIPT TYPE="module">a()</SCRIPT><Script>b()</Script ><script SRC="/x.js"></script>'
    assert _csp_hashes.inline_script_hashes(page) == [_hash("a()"), _hash("b()")]


def test_extractor_skips_external_scripts_even_with_an_empty_src() -> None:
    page = '<script src="/a.js">ignored()</script><script src>ignored()</script><script>kept()</script>'
    assert _csp_hashes.inline_script_hashes(page) == [_hash("kept()")]


def test_extractor_survives_a_greater_than_inside_an_attribute_value() -> None:
    page = '<script data-note="a>b">kept()</script>'
    assert _csp_hashes.inline_script_hashes(page) == [_hash("kept()")]


def test_extractor_keeps_page_order() -> None:
    assert _csp_hashes.inline_script_hashes("<script>one()</script><p>x</p><script>two()</script>") == [
        _hash("one()"),
        _hash("two()"),
    ]
