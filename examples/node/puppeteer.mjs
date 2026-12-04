// Puppeteer through chrome-cell: point browserWSEndpoint at /v1/connect. The cell is leased while
// the connection is open and released by browser.disconnect().
import puppeteer from "puppeteer-core";

const base = (process.env.CHROME_CELL_URL ?? "http://localhost:8080").replace(/\/$/, "");
const token = process.env.CHROME_CELL_TOKEN;
const headers = token ? { Authorization: `Bearer ${token}` } : {};

const browser = await puppeteer.connect({
  browserWSEndpoint: `${base.replace(/^http/, "ws")}/v1/connect`,
  headers,
  defaultViewport: null,
});
try {
  const page = await browser.newPage();
  await page.goto("https://example.com");
  console.log("title:", await page.title());
} finally {
  // disconnect, not close: the gateway owns the browser and resets the cell itself.
  await browser.disconnect();
}
