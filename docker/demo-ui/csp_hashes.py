#!/usr/bin/env python3
"""Print CSP 'sha256-...' sources for every inline <script> in an HTML page.

Usage: curl -s https://demo.example.org/ui/ | python3 docker/demo-ui/csp_hashes.py
"""

from __future__ import annotations

import base64
import hashlib
import re
import sys

for body in re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", sys.stdin.read(), re.S):
    print("'sha256-" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode() + "'")
