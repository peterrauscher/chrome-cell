# /// script
# requires-python = ">=3.12"
# dependencies = ["httpx>=0.28", "playwright>=1.50"]
# ///
"""An explicit session with a human handoff, the way an agent asks a person for help.

1. POST /v1/sessions leases a cell; Playwright attaches to its cdpUrl.
2. The agent works, then hands control to a human (PUT .../lock). While the human holds the
   lock the gateway holds back the agent's CDP calls, so the agent cannot fight the human.
3. The human works in the live view (liveUrl) and hands back from the dashboard, or with the
   curl command printed below. The agent sees the lock return and continues.
4. DELETE /v1/sessions/{id} releases the cell.

    CHROME_CELL_URL=http://localhost:8080 CHROME_CELL_TOKEN=... uv run session_handoff.py
"""

import os
import time

import httpx
from playwright.sync_api import sync_playwright

base = os.environ.get("CHROME_CELL_URL", "http://localhost:8080").rstrip("/")
token = os.environ.get("CHROME_CELL_TOKEN")
headers = {"Authorization": f"Bearer {token}"} if token else {}
# How long the agent waits for the human before giving up.
handoff_timeout = float(os.environ.get("HANDOFF_TIMEOUT", "600"))

api = httpx.Client(base_url=base, headers=headers, timeout=30)
response = api.post("/v1/sessions", json={"holder": "handoff-example", "ttlSeconds": 900})
response.raise_for_status()
session = response.json()
print(f"leased {session['cell']} as session {session['id']}")

try:
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(session["cdpUrl"], headers=headers)
        page = browser.contexts[0].new_page()
        page.goto("https://example.com")
        print("agent opened:", page.title())

        api.put(f"/v1/sessions/{session['id']}/lock", json={"holder": "example-human"})
        print(f"\nA human has control now. Watch and steer: {session['liveUrl']}")
        auth = f"-H 'Authorization: Bearer {token}' " if token else ""
        print(f"Hand back: curl -X DELETE {auth}{base}/v1/sessions/{session['id']}/lock\n")

        deadline = time.monotonic() + handoff_timeout
        while api.get(f"/v1/sessions/{session['id']}").json()["lock"] != "agent":
            if time.monotonic() > deadline:
                raise SystemExit("the human did not hand back in time")
            time.sleep(1)

        print("agent has control again, page is now:", page.url)
        browser.close()
finally:
    api.delete(f"/v1/sessions/{session['id']}")
    print("released", session["cell"])
