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
import re
from pathlib import Path

from bernstein.core.routes.review_board import _board_page_html

_REPO = Path(__file__).resolve().parents[2]
_EDGE = _REPO / "docker" / "demo-ui" / "demo.caddy"
_SPA_INDEX = _REPO / "src" / "bernstein" / "gui" / "static" / "index.html"
_INLINE_SCRIPT = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.S)
_CSP_HASH = re.compile(r"'(sha256-[A-Za-z0-9+/=]+)'")


def _inline_script_hashes(html: str) -> set[str]:
    return {
        "sha256-" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
        for body in _INLINE_SCRIPT.findall(html)
    }


def test_edge_csp_hashes_match_the_inline_scripts_the_demo_serves() -> None:
    allowed = set(_CSP_HASH.findall(_EDGE.read_text(encoding="utf-8")))
    # The demo runs read-only, so the review-board page is the read-only variant.
    served = _inline_script_hashes(_SPA_INDEX.read_text(encoding="utf-8")) | _inline_script_hashes(
        _board_page_html(True)
    )

    assert served, "no inline scripts found; the extraction pattern is stale"
    assert allowed == served, (
        "demo.caddy script-src hashes are out of date: "
        f"missing {sorted(served - allowed)}, stale {sorted(allowed - served)}"
    )
