// Optional browser regression: run with Playwright and the local demo available.
const assert = require("node:assert/strict");
const { chromium } = require("playwright");

const stylesheet = (url) => url.pathname === "/styles.css";
const products = (url) => url.pathname === "/api/v1/products";

function dimensions(svg) {
  return svg.evaluate((element) => {
    const { width, height, visibility } = getComputedStyle(element);
    return { width: parseFloat(width), height: parseFloat(height), visibility };
  });
}

async function checkReloads(browser, catalog, viewport, isMobile) {
  const reducedMotion = isMobile ? "reduce" : "no-preference";
  const page = await browser.newPage({ viewport, isMobile, hasTouch: isMobile, reducedMotion });
  try {
    const card = page.locator(".card-open").first();
    const startup = page.locator("#startup");
    const svg = startup.locator(".startup-print");
    await page.goto(catalog);
    await card.waitFor();

    let listings;
    await page.route(products, async (route) => {
      await listings;
      await route.continue();
    });
    for (const failStyles of [true, false]) {
      let showCards;
      let applyStyles;
      listings = new Promise((resolve) => { showCards = resolve; });
      const cssReady = new Promise((resolve) => { applyStyles = resolve; });
      await page.route(stylesheet, async (route) => {
        if (failStyles) return route.abort();
        await cssReady;
        await route.continue();
      }, { times: 1 });

      await page.reload({ waitUntil: failStyles ? "domcontentloaded" : "commit" });
      await svg.waitFor({ state: "attached" });
      assert.deepEqual(await dimensions(svg), { width: 160, height: 200, visibility: "hidden" });
      if (!failStyles) {
        applyStyles();
        await svg.waitFor();
        const { width, height } = await dimensions(svg);
        assert.ok(width > 0 && width <= 188 && Math.abs(height / width - 1.25) < .01);
        const animation = await startup.locator(".startup-stack").evaluate((element) => getComputedStyle(element).animationName);
        assert.equal(animation, isMobile ? "none" : "startup-float");
      }
      showCards();
      await card.waitFor();
      assert.equal(await startup.isHidden(), true);
    }
  } finally {
    await page.close();
  }
}

async function check() {
  const origin = process.argv[2] ?? "http://127.0.0.1:8090";
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE });
  try {
    const catalog = `${origin}/?q=Rolltop`;
    await checkReloads(browser, catalog, { width: 390, height: 844 }, true);
    await checkReloads(browser, catalog, { width: 1440, height: 900 }, false);
    console.log("Catalog art stays hidden without CSS and is correctly sized once styles apply on reload.");
  } finally {
    await browser.close();
  }
}

check().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
