# Examples

Every example reads `CHROME_CELL_URL` (default `http://localhost:8080`) and, if the gateway has a
token, `CHROME_CELL_TOKEN`. Start a gateway first, for example with `make up`.

| Example | Run |
| --- | --- |
| Python Playwright (sync), `/v1/connect` | `uv run examples/python/playwright_connect.py` |
| Python session lifecycle with human handoff | `uv run examples/python/session_handoff.py` |
| Node Playwright | `cd examples/node && npm ci && npm run playwright` |
| Node Puppeteer (`browserWSEndpoint`) | `cd examples/node && npm ci && npm run puppeteer` |
| Playwright MCP client config | [`mcp/mcp.json`](mcp/mcp.json); check it with `cd examples/node && npm ci && npm run mcp` |
| REST API with curl | `examples/curl/walkthrough.sh` |
