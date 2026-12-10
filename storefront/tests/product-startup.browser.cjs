// Optional browser regression: run with Playwright and the local demo available.
const assert = require("node:assert/strict");
const { chromium } = require("playwright");

const lid = "#product-startup [data-box-lid]";
const gallery = "#product-gallery";
const mobile = { viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true };

function previewPosition(url, product) {
  const prefix = `/api/v1${product.pathname}/photos/`;
  return url.pathname.startsWith(prefix) && !url.search ? Number(url.pathname.slice(prefix.length).split("/", 1)[0]) : 0;
}

async function pause(page, matcher) {
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  await page.route(matcher, async (route) => {
    await gate;
    await route.continue();
  });
  return release;
}

async function checkTap(browser, origin) {
  const page = await browser.newPage(mobile);
  const releases = [];
  try {
    await page.goto(`${origin}/?q=Rolltop`);
    const card = page.locator(".card-open").first();
    await card.waitFor();
    const product = new URL(await card.getAttribute("href"), origin);
    const closedY = Number((await page.locator(lid).getAttribute("d")).split(" ")[1]);
    releases.push(await pause(page, product.href));
    releases.push(await pause(page, (url) => previewPosition(url, product) >= 2));
    const isOriginal = (url) => url.pathname.startsWith(`/api/v1${product.pathname}/photos/`) && url.search === "?size=original";
    releases.push(await pause(page, isOriginal));
    const originals = [];
    page.on("request", (request) => {
      if (isOriginal(new URL(request.url()))) originals.push(request.url());
    });

    // Keep the safety timer out of this assertion: CSS becoming visible on its
    // own or the JS timeout expiring does not mean the lead preview revealed it.
    await page.evaluate(() => {
      const schedule = window.setTimeout.bind(window);
      window.setTimeout = (task, ms, ...args) => schedule(task, ms === 1200 ? 10_000 : ms, ...args);
    });
    await card.tap();
    await page.waitForFunction(({ lid, closedY }) => {
      const y = Number(document.querySelector(lid).getAttribute("d").split(" ")[1]);
      return !document.getElementById("product-startup").hidden
        && Math.abs(y - closedY) > 1;
    }, { lid, closedY }, { timeout: 2000 });
    assert.equal(await page.locator("#product-view main").count(), 0, "animate while product HTML is still pending");
    releases[0]();

    await page.waitForFunction(() => document.getElementById("product-startup").hidden, null, { timeout: 3000 });
    const first = page.locator(`${gallery} .photo-strip-item`).first();
    assert.ok(await first.locator("img").evaluate((image) => image.naturalWidth > 0));
    assert.equal(await page.locator(`${gallery} img`).count(), 1, "card does not wait for the other previews");
    assert.deepEqual(originals, [], "no original competes with pending previews");

    await Promise.all([
      page.waitForRequest((request) => isOriginal(new URL(request.url()))),
      first.tap(),
    ]);
    await page.locator("#photo-dialog[open] .photo-frame canvas").waitFor();
    assert.equal(originals.length, 1, "the selected original is requested even with other previews pending");
    releases[2]();
    await page.locator("#photo-dialog[open] .photo-frame img").waitFor();
    await page.getByRole("button", { name: "Закрыть фото" }).tap();
    releases[1]();
    await page.waitForFunction(() => document.querySelectorAll(".photo-strip-item img").length === 3);
    assert.deepEqual(await page.locator(".photo-strip-item img").evaluateAll((images) => images.map((image) => image.alt)),
      ["Фото 1 из 3", "Фото 2 из 3", "Фото 3 из 3"]);
    return product;
  } finally {
    releases.forEach((release) => release());
    await page.close();
  }
}

async function checkSlowLead(browser, product) {
  const page = await browser.newPage({ ...mobile, reducedMotion: "reduce" });
  const release = await pause(page, (url) => previewPosition(url, product) === 1);
  try {
    await page.goto(product.href, { waitUntil: "domcontentloaded" });
    await page.waitForFunction(() => document.getElementById("product-startup").hidden);
    assert.equal(await page.locator(lid).getAttribute("d"), "M9 102 160 109 211 75 60 68Z");
    assert.equal(await page.locator("h1").isVisible(), true);
    const loading = page.locator(`${gallery} .photo-loading`);
    assert.equal(await loading.isVisible(), true, "a slow lead only blocks its own frame after the budget");
    assert.equal(await loading.textContent(), "");
    assert.equal(await loading.evaluate((element) => getComputedStyle(element, "::before").animationName), "none");
    release();
    await page.waitForFunction(() => document.querySelector(".photo-strip-item img")?.naturalWidth > 0);
    await loading.waitFor({ state: "detached" });
  } finally {
    release();
    await page.close();
  }
}

async function check() {
  const origin = process.argv[2] ?? "http://127.0.0.1:8090";
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE });
  try {
    await checkSlowLead(browser, await checkTap(browser, origin));
    console.log("The box starts on tap; a slow album does not block the card or on-demand fullscreen viewing.");
  } finally {
    await browser.close();
  }
}

check().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
