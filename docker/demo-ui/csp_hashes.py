#!/usr/bin/env python3
"""Print CSP 'sha256-...' sources for every inline <script> in an HTML page.

Usage: curl -s https://demo.example.org/ui/ | python3 docker/demo-ui/csp_hashes.py

The page is read with the standard library's HTML parser, not a regular
expression: tag and attribute names are case-insensitive, an attribute value
may contain ``>``, and an end tag may carry whitespace, and a pattern over the
raw text gets each of those wrong. A script the pattern misses is a script
the content security policy then blocks, and only behind the edge.
"""

from __future__ import annotations

import base64
import hashlib
import sys
from html.parser import HTMLParser


class _InlineScripts(HTMLParser):
    """Collect the text of every ``<script>`` element that has no ``src``."""

    def __init__(self) -> None:
        super().__init__()
        self.bodies: list[str] = []
        self._open: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script":
            # A script with a ``src`` attribute is external even when the value is
            # empty; its inline text is never run, so it needs no hash.
            self._open = None if any(name == "src" for name, _ in attrs) else []

    def handle_data(self, data: str) -> None:
        if self._open is not None:
            self._open.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._open is not None:
            self.bodies.append("".join(self._open))
            self._open = None


def inline_script_hashes(html: str) -> list[str]:
    """Return the CSP source (``'sha256-...'``) of each inline script, in page order."""
    parser = _InlineScripts()
    parser.feed(html)
    parser.close()
    return [
        "'sha256-" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode() + "'" for body in parser.bodies
    ]


def main() -> None:
    for source in inline_script_hashes(sys.stdin.read()):
        print(source)


if __name__ == "__main__":
    main()
