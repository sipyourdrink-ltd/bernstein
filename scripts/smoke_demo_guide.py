"""Reproduce the Bernstein keyboard checks against a compiled UI, with fixture data only.

Run python3 scripts/smoke_demo_guide.py from the repository root
Use Python Playwright and Chromium. Set CHROMIUM to override the browser executable.
Use --out to choose the results directory. No real server is contacted.
"""

import argparse
import hashlib
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

ORIGIN = "https://bernstein.test"
PANEL = "main aside details"
CASES = [
    (568, 320, 1),
    (667, 375, 1),
    (320, 360, 1),
    (320, 568, 2),
    (320, 568, 1),
    (390, 844, 1),
    (768, 670, 1),
    (1280, 768, 1),
]
ROUTES = [
    "/ui/tasks",
    "/ui/agents",
    "/ui/audit",
    "/dashboard/review-board",
    "https://github.com/sipyourdrink-ltd/bernstein#install-and-run",
]
FOCUS = """() => {
 const e = document.activeElement, r=e.getBoundingClientRect();
 const hit = document.elementFromPoint(r.x + r.width/2, r.y + r.height/2);
 const header = document.querySelector('main header').getBoundingClientRect();
 return {target:e.getAttribute('href') || e.getAttribute('aria-label') || e.tagName,
   top:Math.round(r.top), bottom:Math.round(r.bottom), headerBottom:Math.round(header.bottom),
   centerHit:!!hit && e.contains(hit), scrollMarginTop:getComputedStyle(e).scrollMarginTop};
}"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "static",
        nargs="?",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "src/bernstein/gui/static",
    )
    parser.add_argument("--out", type=Path, default=Path(".cache/demo-guide-browser"))
    parser.add_argument("--color-scheme", choices=("light", "dark"), default="light")
    args = parser.parse_args()
    static, out = args.static.resolve(), args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    index = (static / "index.html").read_text()
    assets = {
        name: hashlib.sha256((static / name).read_bytes()).hexdigest()
        for name in re.findall(r"/ui/(assets/index-[\w-]+\.(?:js|css))", index)
    }
    assert len(assets) == 2, assets
    results = {
        "scope": "Compiled UI only. Read-only API fixtures, no live service or real run.",
        "assetsSHA256": assets,
        "cases": [],
        "pageErrors": [],
        "unexpectedRequests": [],
    }
    requests = set()

    def handle(route):
        url = urlsplit(route.request.url)
        key = url.path
        requests.add((route.request.method, key))
        if url.netloc != "bernstein.test" or route.request.method != "GET":
            results["unexpectedRequests"].append([route.request.method, url.netloc, key])
            return route.abort()
        if key.startswith("/ui/"):
            source = (static / key[4:]).resolve()
            if not source.is_relative_to(static):
                return route.abort()
            return route.fulfill(path=source if source.is_file() else static / "index.html")
        if key == "/api/v1/gui-meta":
            return route.fulfill(
                json={
                    "version": "fixture",
                    "readonly": True,
                    "commit": "",
                    "build_time": "0",
                }
            )
        if key == "/api/v1/audit/verify":
            return route.fulfill(json={"status": "empty", "walked": 0, "last_verified_ts": None})
        return route.fulfill(
            json={
                "items": [],
                "tasks": [],
                "agents": [],
                "events": [],
                "pending": [],
                "total": 0,
                "count": 0,
            }
        )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM"))
        results["browser"] = "Chromium " + browser.version
        try:
            for width, height, scale in CASES:
                tag = f"{width}x{height}-font{scale * 100}"
                page = browser.new_page(
                    viewport={"width": width, "height": height},
                    color_scheme=args.color_scheme,
                    reduced_motion="reduce",
                    service_workers="block",
                )
                page.set_default_timeout(7000)
                page.on("pageerror", lambda e: results["pageErrors"].append(str(e)))
                page.route("**/*", handle)
                page.goto(ORIGIN + "/ui/tasks")
                summary = page.locator(PANEL + " summary")
                summary.wait_for()
                page.evaluate('s => document.documentElement.style.fontSize = (s*100)+"%"', scale)
                page.evaluate("() => document.fonts.ready")
                details = page.locator(PANEL)
                assert not details.evaluate("el => el.open")
                summary.focus()
                page.keyboard.press("Enter")
                assert details.evaluate("el => el.open")
                assert details.locator("a").evaluate_all('els => els.map(e => e.getAttribute("href"))') == ROUTES
                size = details.locator("div").first.evaluate("""e => ({
                 width:e.clientWidth, scrollWidth:e.scrollWidth, height:e.clientHeight,
                 maxHeight:parseFloat(getComputedStyle(e).maxHeight), viewportHeight:innerHeight,
                 pageWidth:document.documentElement.scrollWidth})""")
                assert size["width"] >= size["scrollWidth"] and size["pageWidth"] <= width, size
                assert size["height"] <= 0.55 * height + 1, size
                record = {"case": tag, "panel": size, "focus": [], "screenshots": []}
                results["cases"].append(record)

                def capture(label, tag=tag, page=page, record=record):
                    filename = tag + "-" + label + ".png"
                    page.screenshot(path=out / filename, animations="disabled")
                    record["screenshots"].append(filename)

                if width in (390, 1280):
                    capture("guide")
                for key, targets in [
                    ("Tab", ROUTES),
                    ("Shift+Tab", [*ROUTES[-2::-1], "SUMMARY", "Hide demo details"]),
                ]:
                    for expected in targets:
                        page.keyboard.press(key)
                        state = page.evaluate(FOCUS)
                        state["key"] = key
                        record["focus"].append(state)
                        if (
                            (width, height) == (568, 320)
                            and key == "Shift+Tab"
                            and expected in ("/ui/audit", "/ui/tasks", "SUMMARY")
                        ):
                            capture("reverse-" + expected.split("/")[-1].lower())
                        assert state["target"] == expected and state["centerHit"], (
                            tag,
                            state,
                        )
                page.keyboard.press("Tab")
                expect(summary).to_be_focused()
                page.keyboard.press("Space")
                assert not details.evaluate("el=>el.open")
                page.keyboard.press("Enter")
                for _ in range(3):
                    page.keyboard.press("Tab")
                page.keyboard.press("Enter")
                page.wait_for_url(ORIGIN + "/ui/audit")
                summary.wait_for()
                assert not details.evaluate("el=>el.open")
                button = page.get_by_role("button", name="Verify chain", exact=True)
                expect(button).to_be_visible()
                button.click()
                expect(page.get_by_role("dialog")).to_be_visible()
                record["auditDialogOpened"] = True
                page.keyboard.press("Escape")
                expect(page.get_by_role("dialog")).to_have_count(0)
                page.get_by_role("button", name="Hide demo details").click()
                expect(page.get_by_text("Public demo: mock agents · no model calls", exact=True)).to_be_visible()
                expect(page.get_by_role("link", name="Run your own", exact=True)).to_be_visible()
                expect(details).to_have_count(0)
                page.get_by_role("button", name="Show demo details").click()
                expect(summary).to_be_visible()
                record["collapsedDisclosureAndReopen"] = True
                print(tag, "passed", flush=True)
                page.close()
            assert not results["pageErrors"] and not results["unexpectedRequests"], results
            results["passed"] = True
        finally:
            results["requests"] = sorted(requests)
            results.setdefault("passed", False)
            (out / "results.json").write_text(json.dumps(results, indent=2) + "\n")
            browser.close()


if __name__ == "__main__":
    main()
