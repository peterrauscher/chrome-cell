# /// script
# requires-python = ">=3.12"
# dependencies = ["playwright>=1.50"]
# ///
"""Playwright (Python, sync) through chrome-cell.

/v1/connect leases a cell for exactly as long as the connection stays open; closing the browser
releases it. Only the Playwright client is needed: no browser download.

    CHROME_CELL_URL=http://localhost:8080 CHROME_CELL_TOKEN=... uv run playwright_connect.py
"""

import os

from playwright.sync_api import sync_playwright

base = os.environ.get("CHROME_CELL_URL", "http://localhost:8080").rstrip("/")
token = os.environ.get("CHROME_CELL_TOKEN")
headers = {"Authorization": f"Bearer {token}"} if token else {}

with sync_playwright() as p:
    browser = p.chromium.connect_over_cdp(
        "ws" + base.removeprefix("http") + "/v1/connect", headers=headers
    )
    try:
        page = browser.contexts[0].new_page()
        page.goto("https://example.com")
        print("title:", page.title())
        page.screenshot(path="example.png")
        print("saved example.png")
    finally:
        browser.close()
