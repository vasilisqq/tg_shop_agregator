// Run with Playwright and the standalone demo available on loopback.
const assert = require("node:assert/strict");
const { chromium } = require("playwright");

const eventPath = "/api/v1/events";
const eventHeader = "x-storefront-event";
const isEvent = (request) => new URL(request.url()).pathname === eventPath;
const kind = (request) => request.headers()[eventHeader];
const nextEvent = (page, expected) => page.waitForRequest((request) => isEvent(request) && kind(request) === expected);

async function check() {
  const origin = process.argv[2] ?? "http://127.0.0.1:8090";
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE });
  try {
    const context = await browser.newContext({ reducedMotion: "reduce" });
    await context.addCookies([{ name: "fixture", value: "not-for-analytics", url: origin }]);
    const requests = [];
    context.on("request", (request) => { if (isEvent(request)) requests.push(request); });
    const events = () => requests.map(kind);

    const page = await context.newPage();
    await Promise.all([nextEvent(page, "catalog_open"), page.goto(`${origin}/?sort=newest`)]);
    const firstCard = page.locator(".card-open").first();
    await firstCard.waitFor();
    const product = await firstCard.evaluate((link) => link.href);
    assert.deepEqual(events(), ["catalog_open"]);

    // Fetching a lot's HTML or warming the listings API is not a buyer opening a page.
    await page.evaluate(async (href) => {
      await Promise.all([href, "/api/v1/products?limit=2", "/api/v1/filters"].map((url) => fetch(url)));
    }, product);
    assert.deepEqual(events(), ["catalog_open"]);

    await Promise.all([nextEvent(page, "product_open"), firstCard.press("Enter")]);
    await page.locator("#product-view .product-back").press("Enter");
    await firstCard.waitFor();
    assert.deepEqual(events(), ["catalog_open", "product_open"]);

    const missing = await page.request.get(`${origin}/products/00000000-0000-4000-8000-000000000000`);
    assert.equal(missing.status(), 404);
    await page.route(product, (route) => route.fulfill({ response: missing }), { times: 1 });
    await firstCard.press("Enter");
    await page.getByRole("heading", { name: "Объявление уже неактуально" }).waitFor();
    await page.locator("#product-view .product-back").press("Enter");
    await firstCard.waitFor();
    await page.getByText("Дешевле", { exact: true }).click();
    await firstCard.waitFor();
    assert.deepEqual(events(), ["catalog_open", "product_open"]);

    await Promise.all([nextEvent(page, "product_open"), firstCard.press("Enter")]);
    await Promise.all([
      nextEvent(page, "channel_click"),
      page.getByRole("link", { name: "Посмотреть в канале" }).click(),
    ]);
    await page.getByText(/Тестовое действие «Посмотреть в канале»/).waitFor();

    // A standalone product URL uses the same counter, but only on activation.
    const direct = await context.newPage();
    await direct.addInitScript(() => {
      let state = "hidden";
      let prerendering = true;
      Object.defineProperty(document, "visibilityState", { get: () => state });
      Object.defineProperty(document, "prerendering", { get: () => prerendering });
      window.reveal = (activate) => {
        state = "visible";
        prerendering = !activate;
        document.dispatchEvent(new Event(activate ? "prerenderingchange" : "visibilitychange"));
      };
    });
    await direct.goto(product);
    await direct.locator("#product-startup").waitFor({ state: "hidden" });
    await direct.evaluate(() => window.reveal(false));
    assert.deepEqual(events(), ["catalog_open", "product_open", "product_open", "channel_click"]);
    await Promise.all([nextEvent(direct, "product_open"), direct.evaluate(() => window.reveal(true))]);
    await direct.evaluate(() => window.reveal(true));

    // Even an unavailable stats endpoint must not interrupt the Telegram link.
    await direct.route(`**${eventPath}`, (route) => route.fulfill({ status: 503 }), { times: 1 });
    await Promise.all([
      nextEvent(direct, "seller_click"),
      direct.getByRole("link", { name: "Написать продавцу" }).press("Enter"),
    ]);
    await direct.getByText(/Тестовое действие «Написать продавцу»/).waitFor();
    assert.deepEqual(events(), [
      "catalog_open", "product_open", "product_open", "channel_click", "product_open", "seller_click",
    ]);

    for (const request of requests) {
      assert.equal(request.method(), "POST");
      assert.equal(new URL(request.url()).search, "");
      assert.equal(request.postData(), null);
      const headers = await request.allHeaders();
      assert.equal(headers.referer ?? "", "");
      assert.equal(headers.cookie ?? "", "");
    }
    console.log("Only shown views and Telegram clicks were counted; analytics did not block navigation.");
  } finally {
    await browser.close();
  }
}

check().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
