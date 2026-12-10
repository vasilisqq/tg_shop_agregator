// Optional browser regression: run with Playwright and the local demo available.
const assert = require("node:assert/strict");
const { chromium } = require("playwright");

const firstPage = ({ pathname, searchParams }) => pathname === "/api/v1/products" && searchParams.get("offset") === "0";

async function check() {
  const origin = process.argv[2] ?? "http://127.0.0.1:8090";
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE });
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 640 }, isMobile: true, hasTouch: true });
    await page.addInitScript(() => {
      window.swipeModes = [];
      window.TelegramWebviewProxy = {
        postEvent(name, data) {
          if (name === "web_app_setup_swipe_behavior") window.swipeModes.push(JSON.parse(data).allow_vertical_swipe);
        },
      };
    });
    const errors = [];
    const listings = [];
    const documents = [];
    page.on("pageerror", (error) => errors.push(error.message));
    page.on("request", (request) => {
      if (firstPage(new URL(request.url()))) listings.push(request.url());
      if (request.isNavigationRequest()) documents.push(request.url());
    });
    const catalog = `${origin}/?q=e&min=2000&sort=price_desc`;
    const initial = page.waitForResponse((response) => firstPage(new URL(response.url())));
    await page.goto(catalog);
    const before = (await (await initial).json()).items;
    const cards = page.locator(".card-open");
    const indicator = page.locator("#catalog-pull");
    const icon = indicator.locator("svg");
    const iconAnimation = () => icon.evaluate((element) => getComputedStyle(element).animationName);
    const panel = page.locator("#catalog-page");
    const panelTop = () => panel.evaluate((element) => element.getBoundingClientRect().top);
    await cards.last().waitFor();
    assert.ok(before.length > 2);
    assert.equal(await page.evaluate(() => window.swipeModes.at(-1)), false);

    // Exercise native browser scrolling and cancellation, not synthetic DOM events.
    const cdp = await page.context().newCDPSession(page);
    const touch = (type, ...touchPoints) => cdp.send("Input.dispatchTouchEvent", { type, touchPoints });
    async function drag(dx, dy, x = 100, y = 208) {
      await touch("touchStart", { x, y });
      for (const fraction of [.02, .08, .2, .4, .6, .8, 1]) {
        await touch("touchMove", { x: x + fraction * dx, y: y + fraction * dy });
      }
    }
    async function swipe(dx, dy, x, y) {
      await drag(dx, dy, x, y);
      await touch("touchEnd");
    }
    async function center(selector) {
      const { x, y, width, height } = await page.locator(selector).boundingBox();
      return [x + width / 2, y + height / 2];
    }

    await swipe(0, -150);
    await page.waitForFunction(() => scrollY > 40);
    await page.evaluate(() => scrollTo(0, 60));
    await swipe(0, 140);
    await page.waitForFunction(() => scrollY === 0);
    const rest = await panelTop();
    const waitForRest = () => page.waitForFunction((top) =>
      Math.abs(document.querySelector("#catalog-page").getBoundingClientRect().top - top) < 1, rest);
    await drag(0, 42);
    const smallPull = (await panelTop()) - rest;
    assert.ok(smallPull > 8 && smallPull < 42, "the catalog should follow the finger with resistance");
    assert.equal(await icon.isVisible(), true);
    assert.equal(await indicator.getAttribute("data-state"), "pull");
    await touch("touchEnd");
    await waitForRest();
    await swipe(126, 20);
    await drag(0, 110);
    assert.equal(await indicator.getAttribute("data-state"), "ready");
    const bigPull = (await panelTop()) - rest;
    assert.ok(bigPull > smallPull && bigPull <= 64);
    assert.equal(await page.evaluate(() => scrollY), 0, "feedback does not scroll the document");
    const badge = await indicator.boundingBox();
    assert.ok(badge.y + badge.height < (await page.locator("#search").boundingBox()).y);
    await touch("touchMove", { x: 100, y: 240 });
    await touch("touchEnd");
    await waitForRest();
    await drag(0, 110);
    await touch("touchCancel");
    await waitForRest();
    await touch("touchStart", { id: 1, x: 100, y: 208 }, { id: 2, x: 160, y: 208 });
    await touch("touchMove", { id: 1, x: 100, y: 318 }, { id: 2, x: 160, y: 318 });
    await touch("touchEnd");

    const search = page.locator("#search");
    await search.tap();
    assert.equal(await search.evaluate((input) => input === document.activeElement), true);
    await swipe(0, 110, ...await center("#search"));
    assert.equal(await indicator.isHidden(), true, "do not compete with editing a focused search");
    await search.blur();
    await page.locator("#filter-button").tap();
    const dialog = page.locator("#filter-dialog");
    await dialog.waitFor();
    const { y, height } = await page.locator("#filter-fields").boundingBox();
    await swipe(0, Math.min(110, height - 13), 105, Math.round(y) + 8);
    await dialog.getByRole("button", { name: "Закрыть фильтры" }).tap();
    assert.equal(await indicator.isHidden(), true);
    assert.equal(listings.length, 1);

    const fresh = before.filter((item) => item.id !== before[1].id);
    fresh[0].price = "99 999 ₽";
    const success = { json: { items: fresh, next_offset: null } };
    let respond;
    let reply = new Promise((resolve) => { respond = resolve; });
    await page.route(firstPage, async (route) => route.fulfill(await reply));
    const original = await cards.first().elementHandle();
    await drag(0, 110, ...await center("#search"));
    assert.equal(await indicator.getAttribute("data-state"), "ready");
    assert.equal(await indicator.isVisible(), true, "a pull can start over the search bar");
    assert.equal(listings.length, 1, "do not refresh before release");
    const started = page.waitForRequest((request) => firstPage(new URL(request.url())));
    await touch("touchEnd");
    await started;
    assert.equal(await indicator.getAttribute("data-state"), "loading");
    assert.equal(await icon.isVisible(), true);
    assert.equal(await iconAnimation(), "catalog-spin");
    assert.ok((await panelTop()) - rest > 20, "leave room for the icon until the reply is visible");
    assert.equal(await search.evaluate((input) => input === document.activeElement), false, "a pull is not a tap");
    assert.equal(await original.evaluate((link) => link.isConnected), true);
    await swipe(0, 110);
    assert.equal(listings.length, 2, "ignore a second pull while the first is pending");
    respond(success);
    await page.locator("#items").getByText("99 999 ₽", { exact: true }).waitFor();
    await indicator.waitFor({ state: "hidden" });
    await waitForRest();
    assert.equal(await cards.count(), before.length - 1);
    assert.equal(await cards.evaluateAll((links, id) => links.some((link) => link.pathname === `/products/${id}`), before[1].id), false);
    assert.equal(await page.locator("#search").inputValue(), "e");
    assert.equal(await page.locator("#filter-summary").textContent(), "от 2 000 ₽");
    assert.equal(await page.locator('[name="sort"]:checked').inputValue(), "price_desc");
    assert.equal(page.url(), catalog);

    reply = Promise.resolve({ status: 503, json: { detail: "Catalog unavailable" } });
    const kept = await cards.first().elementHandle();
    await swipe(0, 110, ...await center("#filter-button"));
    await page.locator('#catalog-pull[data-state="error"]').waitFor();
    assert.equal(await dialog.isHidden(), true);
    assert.equal(await kept.evaluate((link) => link.isConnected), true);
    assert.equal(await cards.count(), before.length - 1);
    reply = Promise.resolve(success);
    await page.evaluate(() => scrollTo(0, 1));
    await page.waitForFunction(() => scrollY === 1);
    await indicator.evaluate((element) => {
      let started;
      const observer = new MutationObserver(() => {
        if (!element.hidden && element.dataset.state === "loading") started ??= performance.now();
        if (element.hidden && started !== undefined) {
          window.pullFeedbackMs = performance.now() - started;
          observer.disconnect();
        }
      });
      observer.observe(element, { attributeFilter: ["hidden", "data-state"] });
    });
    const retried = page.waitForResponse((response) => firstPage(new URL(response.url())));
    await swipe(0, 110, ...await center('.choice:has([value="price_asc"])'));
    assert.equal((await retried).status(), 200);
    await indicator.waitFor({ state: "hidden" });
    assert.ok(await page.evaluate(() => window.pullFeedbackMs) >= 270, "a fast reply should not flash the icon");
    assert.equal(await page.locator('[name="sort"]:checked').inputValue(), "price_desc");
    assert.deepEqual(listings, Array(4).fill(listings[0]));

    await cards.first().tap();
    const back = page.locator("#product-view .product-back");
    await back.waitFor();
    assert.equal(await page.evaluate(() => window.swipeModes.at(-1)), true);
    await swipe(0, 110);
    assert.equal(listings.length, 4, "no refresh gesture on a product page");
    await back.tap();
    await cards.first().waitFor();
    assert.equal(await page.evaluate(() => window.swipeModes.at(-1)), false);
    assert.equal(listings.length, 4, "an ordinary product return still reuses the list");

    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.evaluate(() => scrollTo(0, 0));
    await waitForRest();
    reply = new Promise((resolve) => { respond = resolve; });
    await drag(0, 110);
    assert.equal(await icon.isVisible(), true);
    assert.equal(await panelTop(), rest);
    const reduced = page.waitForRequest((request) => firstPage(new URL(request.url())));
    await touch("touchEnd");
    await reduced;
    assert.equal(await icon.isVisible(), true);
    assert.equal(await iconAnimation(), "none");
    respond(success);
    await indicator.waitFor({ state: "hidden" });
    assert.deepEqual(listings, Array(5).fill(listings[0]));
    assert.deepEqual(documents, [catalog]);
    assert.deepEqual(errors, []);
    console.log("Pull-to-refresh follows touch, keeps quick feedback visible, respects reduced motion and refreshes only on release.");
  } finally {
    await browser.close();
  }
}

check().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
