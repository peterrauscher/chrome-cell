"""Pages the scenarios render. `data:` URLs keep every scenario independent of the network."""

from __future__ import annotations

from urllib.parse import quote

from playwright.sync_api import Page, Route

# Cookies and localStorage need a real origin, which data: URLs lack. Playwright answers requests
# to this origin itself (CDP Fetch interception), so no server or network is involved.
ORIGIN = "http://e2e.test"


def open_origin(page: Page) -> None:
    """Navigate `page` to ORIGIN, served by the test itself."""

    def serve(route: Route) -> None:
        route.fulfill(status=200, content_type="text/html", body="<title>origin</title>")

    page.route(f"{ORIGIN}/**", serve)
    page.goto(f"{ORIGIN}/")


def store_state(page: Page, value: str) -> None:
    """Leave `value` in a persistent cookie and in localStorage of ORIGIN."""
    open_origin(page)
    page.evaluate(
        "v => { document.cookie = `e2e=${v}; max-age=86400; path=/`;"
        " localStorage.setItem('e2e', v); }",
        value,
    )


def read_state(page: Page) -> dict[str, str | None]:
    """The cookie and localStorage values store_state left, or None for each that is missing."""
    open_origin(page)
    return page.evaluate(
        "() => ({cookie: (document.cookie.match(/(?:^|; )e2e=([^;]*)/) || [])[1] || null,"
        " storage: localStorage.getItem('e2e')})"
    )


def data_url(html: str) -> str:
    return "data:text/html," + quote(html)


def marker_page(marker: str) -> str:
    """A visibly non-blank page whose title is `marker`."""
    return data_url(
        f"<title>{marker}</title>"
        '<body style="margin:0;height:100vh;'
        'background:linear-gradient(135deg,#0b7285,#e8590c);font:48px sans-serif;color:#fff">'
        f'<h1 id="marker" style="margin:0;padding:40px">{marker}</h1></body>'
    )


# One button covering the viewport: a click anywhere sets the title, keys are appended to it.
INPUT_PAGE = data_url(
    "<title>ready</title>"
    '<body style="margin:0"><button style="width:100vw;height:100vh;font-size:40px"'
    " onclick=\"document.title='clicked'\""
    " onkeydown=\"document.title+=':'+event.key\">press</button>"
    "<script>document.querySelector('button').focus()</script></body>"
)
