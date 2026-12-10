// Optional browser regression: run with Playwright and the local demo available.
const assert = require("node:assert/strict");
const { chromium } = require("playwright");

const firstPage = ({ pathname, searchParams }) => pathname === "/api/v1/products" && searchParams.get("offset") === "0";

async function check() {
  const origin = process.argv[2] ?? "http://127.0.0.1:8090";
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE });
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 640 }, isMobile: true, hasTouch: true, deviceScaleFactor: 3 });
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
    let catalogOpens = 0;
    page.on("pageerror", (error) => errors.push(error.message));
    page.on("request", (request) => {
      const url = new URL(request.url());
      if (firstPage(url)) listings.push(request.url());
      if (url.pathname === "/api/v1/events" && request.headers()["x-storefront-event"] === "catalog_open") catalogOpens++;
      if (request.isNavigationRequest()) documents.push(request.url());
    });
    const catalog = `${origin}/?q=e&min=2000&sort=price_desc`;
    const initial = page.waitForResponse((response) => firstPage(new URL(response.url())));
    await page.goto(catalog);
    const before = (await (await initial).json()).items;
    const cards = page.locator(".card-open");
    const cover = page.locator("#items .card-media").first();
    const grid = page.locator("#items");
    const toolbar = page.locator(".catalog-tools");
    const summary = page.locator("#filter-summary");
    const indicator = page.locator("#catalog-pull");
    const icon = indicator.locator("svg");
    const iconAnimation = () => icon.evaluate((element) => getComputedStyle(element).animationName);
    await cards.last().waitFor();
    await cover.locator("img").waitFor();
    assert.ok(before.length > 2);
    assert.equal(await page.evaluate(() => window.swipeModes.at(-1)), false);
    const rest = (await grid.boundingBox()).y;
    const toolbarRest = await toolbar.boundingBox();
    const summaryRest = await summary.boundingBox();
    const waitForRest = () => page.waitForFunction((top) => scrollY === 0 &&
      Math.abs(document.querySelector("#items").getBoundingClientRect().top - top) < 1, rest);

    async function assertFeedback() {
      assert.deepEqual(await toolbar.boundingBox(), toolbarRest, "search, sort and filters stay put");
      assert.deepEqual(await summary.boundingBox(), summaryRest);
      const badge = await indicator.boundingBox();
      const { y: cardTop } = await grid.boundingBox();
      assert.ok(badge.y >= summaryRest.y + summaryRest.height, "the badge is below the filters");
      assert.ok(badge.y + badge.height <= cardTop, "the badge is above the first row of cards");
      return cardTop - rest;
    }

    // Exercise native browser scrolling and cancellation, not synthetic DOM events.
    const cdp = await page.context().newCDPSession(page);
    const touch = (type, ...touchPoints) => cdp.send("Input.dispatchTouchEvent", { type, touchPoints });
    async function center(locator) {
      const { x, y, width, height } = await locator.boundingBox();
      return [x + width / 2, y + height / 2];
    }
    async function coverPoint() {
      const point = await center(cover);
      const hitsCard = await cover.evaluate((media, [x, y]) =>
        document.elementFromPoint(x, y)?.closest(".card") === media.closest(".card"), point);
      assert.equal(hitsCard, true, "the photo coordinates hit an actual card, including its tap target");
      return point;
    }
    async function drag(dx, dy, ...point) {
      const [x, y] = point.length ? point : await coverPoint();
      await touch("touchStart", { x, y });
      for (const fraction of [.02, .08, .2, .4, .6, .8, 1]) {
        await touch("touchMove", { x: x + fraction * dx, y: y + fraction * dy });
      }
    }
    async function swipe(dx, dy, ...point) {
      await drag(dx, dy, ...point);
      await touch("touchEnd");
    }

    await swipe(0, -150);
    await page.waitForFunction(() => scrollY > 60);
    await page.evaluate(() => scrollTo(0, 60));
    await drag(0, 140);
    await page.waitForFunction(() => scrollY === 0);
    assert.equal(await indicator.isHidden(), true, "a native scroll to the top is not a pull to refresh");
    await touch("touchEnd");
    await waitForRest();
    await drag(0, 42);
    assert.equal(await icon.isVisible(), true);
    assert.equal(await indicator.getAttribute("data-state"), "pull");
    const smallPull = await assertFeedback();
    assert.ok(smallPull > 8 && smallPull < 42, "the cards follow the finger with resistance");
    await touch("touchEnd");
    await waitForRest();
    await swipe(126, 20);
    const [x, y] = await coverPoint();
    await drag(0, 110, x, y);
    assert.equal(await indicator.getAttribute("data-state"), "ready");
    const bigPull = await assertFeedback();
    assert.ok(bigPull > smallPull && bigPull <= 64);
    assert.equal(await page.evaluate(() => scrollY), 0, "feedback does not scroll the document");
    await touch("touchMove", { x, y: y + 32 });
    await touch("touchEnd");
    await waitForRest();
    await drag(0, 110);
    await touch("touchCancel");
    await waitForRest();
    await touch("touchStart", { id: 1, x, y }, { id: 2, x: x + 60, y });
    await touch("touchMove", { id: 1, x, y: y + 110 }, { id: 2, x: x + 60, y: y + 110 });
    await touch("touchEnd");
    assert.equal(await indicator.isHidden(), true);

    const fresh = before.filter((item) => item.id !== before[1].id);
    fresh[0].price = "99 999 ₽";
    const success = { json: { items: fresh, next_offset: null } };
    let respond;
    let reply = new Promise((resolve) => { respond = resolve; });
    await page.route(firstPage, async (route) => route.fulfill(await reply));
    const original = await cards.first().elementHandle();
    await drag(0, 110);
    assert.equal(await indicator.getAttribute("data-state"), "ready");
    assert.ok(await assertFeedback() > 20);
    assert.equal(listings.length, 1, "do not refresh before release");
    const started = page.waitForRequest((request) => firstPage(new URL(request.url())));
    await touch("touchEnd");
    await started;
    assert.equal(await indicator.getAttribute("data-state"), "loading");
    assert.equal(await icon.isVisible(), true);
    assert.equal(await iconAnimation(), "catalog-spin");
    assert.ok(await assertFeedback() > 20, "leave room for the icon until the reply is visible");
    assert.equal(page.url(), catalog, "pulling on the photo does not open the card");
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

    const search = page.locator("#search");
    await search.tap();
    assert.equal(await search.evaluate((input) => input === document.activeElement), true);
    await swipe(0, 110, ...await center(search));
    assert.equal(await indicator.isHidden(), true, "do not compete with editing a focused search");
    await search.blur();
    const filterButton = page.locator("#filter-button");
    const dialog = page.locator("#filter-dialog");
    await drag(0, 110, ...await center(filterButton));
    assert.equal(await indicator.isHidden(), true, "the filter toolbar is not the pull target");
    await touch("touchEnd");
    await filterButton.tap();
    await dialog.waitFor();
    const fields = await page.locator("#filter-fields").boundingBox();
    await swipe(0, Math.min(110, fields.height - 13), 105, Math.round(fields.y) + 8);
    await dialog.getByRole("button", { name: "Закрыть фильтры" }).tap();
    assert.equal(await indicator.isHidden(), true);
    assert.equal(listings.length, 2);

    reply = Promise.resolve({ status: 503, json: { detail: "Catalog unavailable" } });
    const kept = await cards.first().elementHandle();
    await swipe(0, 110);
    await page.locator('#catalog-pull[data-state="error"]').waitFor();
    await assertFeedback();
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
    await drag(0, 110);
    assert.equal(await page.evaluate(() => scrollY), 1, "feedback must not scroll a near-top start out of range");
    await touch("touchEnd");
    assert.equal((await retried).status(), 200);
    await indicator.waitFor({ state: "hidden" });
    assert.ok(await page.evaluate(() => window.pullFeedbackMs) >= 270, "a fast reply should not flash the icon");
    assert.equal(await page.locator('[name="sort"]:checked').inputValue(), "price_desc");
    assert.deepEqual(listings, Array(4).fill(listings[0]));

    await page.touchscreen.tap(...await coverPoint());
    const back = page.locator("#product-view .product-back");
    await back.waitFor();
    assert.equal(await page.evaluate(() => window.swipeModes.at(-1)), true);
    await swipe(0, 110, 100, 208);
    assert.equal(await indicator.isHidden(), true);
    assert.equal(listings.length, 4, "no refresh gesture on a product page");
    await back.tap();
    await cards.first().waitFor();
    assert.equal(await page.evaluate(() => window.swipeModes.at(-1)), false);
    assert.equal(listings.length, 4, "an ordinary product return still reuses the list");

    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.evaluate(() => scrollTo(0, 0));
    await waitForRest();
    reply = new Promise((resolve) => { respond = resolve; });
    const [reducedX, reducedY] = await coverPoint();
    await drag(0, 42, reducedX, reducedY);
    const staticGap = await assertFeedback();
    await touch("touchMove", { x: reducedX, y: reducedY + 110 });
    assert.equal(await icon.isVisible(), true);
    assert.equal(await assertFeedback(), staticGap, "the reduced-motion badge doesn't follow the finger");
    const reduced = page.waitForRequest((request) => firstPage(new URL(request.url())));
    await touch("touchEnd");
    await reduced;
    assert.equal(await icon.isVisible(), true);
    assert.equal(await iconAnimation(), "none");
    assert.equal(await assertFeedback(), staticGap);
    respond(success);
    await indicator.waitFor({ state: "hidden" });
    assert.deepEqual(listings, Array(5).fill(listings[0]));
    assert.equal(catalogOpens, 1, "refreshing and returning don't count as more catalog opens");
    assert.deepEqual(documents, [catalog]);
    assert.deepEqual(errors, []);
    console.log("Pulling a card photo refreshes on release, with feedback above the cards and the toolbar stationary.");
  } finally {
    await browser.close();
  }
}

check().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
