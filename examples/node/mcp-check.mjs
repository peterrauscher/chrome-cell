// Proves examples/mcp/mcp.json works: starts @playwright/mcp over stdio exactly as an MCP client
// would, pointed at the gateway, then navigates and takes an accessibility snapshot. The MCP
// server's browser connection leases a cell through the root /json/version + /v1/connect flow.
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";

const base = (process.env.CHROME_CELL_URL ?? "http://localhost:8080").replace(/\/$/, "");
const token = process.env.CHROME_CELL_TOKEN;
const env = { ...process.env };
if (token) env.PLAYWRIGHT_MCP_CDP_HEADERS = `Authorization: Bearer ${token}`;

const transport = new StdioClientTransport({
  command: "node_modules/.bin/playwright-mcp",
  args: ["--cdp-endpoint", base],
  env,
});
const client = new Client({ name: "chrome-cell-mcp-check", version: "1.0.0" });
await client.connect(transport);
try {
  const { tools } = await client.listTools();
  console.log(`connected: ${tools.length} tools`);
  const html = "<title>chrome-cell MCP</title><h1>Hello from a chrome-cell</h1><button>Press</button>";
  await client.callTool({
    name: "browser_navigate",
    arguments: { url: `data:text/html,${encodeURIComponent(html)}` },
  });
  const snapshot = await client.callTool({ name: "browser_snapshot", arguments: {} });
  const text = snapshot.content.map((part) => part.text ?? "").join("\n");
  if (!text.includes("Hello from a chrome-cell") || !text.includes("Press")) {
    throw new Error(`snapshot misses the page content:\n${text}`);
  }
  console.log(text.split("\n").filter((line) => line.includes("- ")).join("\n"));
  console.log("MCP check passed");
} finally {
  await client.close();
}
