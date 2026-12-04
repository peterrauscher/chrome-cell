// Playwright (Node) through chrome-cell: /v1/connect leases a cell for exactly as long as this
// connection stays open, and closing the browser releases it.
import { chromium } from "playwright-core";

const base = (process.env.CHROME_CELL_URL ?? "http://localhost:8080").replace(/\/$/, "");
const token = process.env.CHROME_CELL_TOKEN;
const headers = token ? { Authorization: `Bearer ${token}` } : {};

const browser = await chromium.connectOverCDP(`${base.replace(/^http/, "ws")}/v1/connect`, { headers });
try {
  const page = await browser.contexts()[0].newPage();
  await page.goto("https://example.com");
  console.log("title:", await page.title());
  await page.screenshot({ path: "example.png" });
  console.log("saved example.png");
} finally {
  await browser.close();
}
