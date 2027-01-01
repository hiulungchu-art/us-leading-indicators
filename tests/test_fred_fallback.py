"""Run with python tests/test_fred_fallback.py (requires Playwright and Chromium)."""
import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

DOCS = Path(__file__).resolve().parents[1] / "docs"


def test_fred_fallback():
    rows = {
        sid: dict(label_zh=sid, date="2025-01-02", value=1, value_fmt="1.00", history=[])
        for sid in ("DGS2", "DGS5", "DGS10")
    }
    rows["DGS2"]["stale"] = rows["DGS10"]["stale"] = True

    def serve(route):
        url = urlsplit(route.request.url)
        if url.hostname != "dashboard.test":
            return route.abort()
        if url.path in ("/index.html", "/js/live-engine.js"):
            return route.fulfill(path=DOCS / url.path[1:])
        if url.path == "/data.json":
            return route.fulfill(json={"fred": rows})
        return route.fulfill(json={})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", serve)
        page.goto("https://dashboard.test/index.html")
        notice = page.locator("#fred-fallback")
        expect(notice).to_be_visible()
        expect(notice).to_contain_text("DGS2, DGS10")
        cards = page.locator("#indicators-grid .ind-card")
        expect(cards.filter(has_text="Previous reading")).to_have_count(2)
        expect(cards.filter(has_text="DGS2")).to_contain_text("2025-01-02")
        expect(cards.filter(has_text="DGS5")).not_to_contain_text("Previous reading")

        for row in rows.values():
            row.pop("stale", None)
        page.locator("#btn-refresh").click()
        expect(notice).to_be_hidden()
        expect(cards.filter(has_text="Previous reading")).to_have_count(0)
        expect(cards).to_have_count(3)
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    test_fred_fallback()
