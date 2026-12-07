// Optional browser regression: run with Playwright and the local demo available.
const assert = require("node:assert/strict");
const { chromium } = require("playwright");

async function loadCards(page) {
  const cards = page.locator(".card-open");
  await cards.first().waitFor();
  while (await page.locator("#feed-end").isVisible()) {
    const count = await cards.count();
    await page.evaluate(() => scrollTo(0, document.body.scrollHeight));
    await page.waitForFunction((length) => document.querySelectorAll(".card-open").length > length, count);
  }
  await page.waitForFunction(() => !document.querySelector(".cover-pending"));
  return cards;
}

function catalogRequests(requests, start) {
  return requests.slice(start).filter((request) => {
    const { pathname, search } = new URL(request.url());
    return request.isNavigationRequest() || ["/api/v1/products", "/api/v1/filters"].includes(pathname) || search === "?size=cover";
  }).map((request) => request.url());
}

async function checkUnavailable(page, catalog, requests, how) {
  const cards = await loadCards(page);
  const card = cards.nth(5);
  await card.scrollIntoViewIfNeeded();
  const product = await card.evaluate((link) => link.href);
  const top = await page.evaluate(() => scrollY);
  const api = (url) => url.pathname === "/api/v1/products";
  const listing = new URL(requests.find((request) => api(new URL(request.url()))).url());
  listing.searchParams.set("limit", "24");
  const original = (await (await page.request.get(listing.href)).json()).items;
  const goneId = new URL(product).pathname.split("/").at(-1);
  const fresh = original.filter(({ id }) => id !== goneId);
  assert.equal(fresh.length, await cards.count() - 1);
  fresh[0].price = "99 999 ₽";

  // The sale and another lot's price change only become visible in fresh results.
  const missing = new URL(product);
  missing.pathname = "/products/00000000-0000-4000-8000-000000000000";
  const unavailable = await page.request.get(missing.href);
  assert.equal(unavailable.status(), 404);
  await page.route((url) => url.href === product, (route) => route.fulfill({ response: unavailable }), { times: 1 });
  const publish = (route) => {
    const offset = Number(new URL(route.request().url()).searchParams.get("offset"));
    const end = offset + 2;
    return route.fulfill({ json: { items: fresh.slice(offset, end), next_offset: end < fresh.length ? end : null } });
  };
  await page.route(api, publish);
  const before = requests.length;
  try {
    await card.press("Enter");
    await page.getByRole("heading", { name: "Объявление уже неактуально" }).waitFor();
    assert.equal(await page.locator("#product-view .product-actions, #product-view .product-gallery").count(), 0);
    assert.deepEqual(catalogRequests(requests, before), [], "do not refresh while still on the unavailable page");

    if (how === "arrow") await page.locator("#product-view .product-back").press("Enter");
    else await page.goBack({ waitUntil: "commit" });
    await page.waitForURL(catalog);
    await page.locator("#items").getByText("99 999 ₽", { exact: true }).waitFor();
    await page.waitForFunction((saved) => {
      const max = document.documentElement.scrollHeight - innerHeight;
      const target = document.getElementById("feed-end").hidden ? Math.min(saved, max) : saved;
      return Math.abs(scrollY - target) <= 1;
    }, top);
    assert.equal(await cards.evaluateAll((links, href) => links.some((link) => link.href === href), product), false);
    assert.equal(await page.locator("#search").inputValue(), "e");
    assert.equal(await page.locator('[name="sort"]:checked').inputValue(), "price_desc");
    assert.equal(requests.slice(before).some((request) => request.isNavigationRequest()), false);
    const pages = requests.slice(before).map((request) => new URL(request.url())).filter(api);
    const first = pages.filter((url) => url.searchParams.get("offset") === "0");
    assert.equal(first.length, 1);
    for (const key of ["q", "min_price", "sort", "currency"]) {
      assert.equal(first[0].searchParams.get(key), listing.searchParams.get(key));
    }
  } finally {
    await page.unroute(api, publish);
  }
}

async function check() {
  const origin = process.argv[2] ?? "http://127.0.0.1:8090";
  const browser = await chromium.launch({
    executablePath: process.env.CHROMIUM_EXECUTABLE,
    args: ["--disable-back-forward-cache"],
  });
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 530 } });
    const catalog = `${origin}/?q=e&min=2000&sort=price_desc`;
    const requests = [];
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    page.on("request", (request) => requests.push(request));
    // Exercise a deep return using several batches of the same 12 demo items.
    await page.route((url) => url.pathname === "/api/v1/products", (route) => {
      const url = new URL(route.request().url());
      url.searchParams.set("limit", "2");
      return route.continue({ url: url.href });
    });
    await page.goto(catalog);
    const card = (await loadCards(page)).nth(5);
    await card.scrollIntoViewIfNeeded();
    await card.focus();
    const product = await card.evaluate((link) => link.href);
    const top = await page.evaluate(() => {
      window.catalogCheck = {
        card: document.activeElement,
        items: [...document.querySelectorAll("#items .card")],
        photo: document.querySelector("#items img"),
        departed: false,
        loaderChanged: false,
      };
      addEventListener("pagehide", () => { window.catalogCheck.departed = true; });
      const observer = new MutationObserver(() => { window.catalogCheck.loaderChanged = true; });
      for (const id of ["loading", "startup"]) {
        observer.observe(document.getElementById(id), { attributeFilter: ["hidden"] });
      }
      return scrollY;
    });
    assert.ok(top > 400);
    const before = requests.length;
    const arrow = page.locator("#product-view .product-back");
    await card.press("Enter");
    for (const how of ["arrow", "browser", "arrow"]) {
      await page.waitForURL(product);
      await arrow.waitFor();
      if (how === "arrow") await arrow.press("Enter");
      else await page.goBack({ waitUntil: "commit" });
      await page.waitForURL(catalog);
      await page.locator("#catalog-page").waitFor();
      assert.equal(await page.evaluate((expected) => {
        const saved = window.catalogCheck;
        return saved && !saved.departed && !saved.loaderChanged && saved.card === document.activeElement
          && saved.items.every((node, index) => node === document.getElementById("items").children[index])
          && saved.photo === document.querySelector("#items img") && Math.abs(scrollY - expected) <= 1
          && document.querySelector("#search").value === "e"
          && document.querySelector('[name="sort"]:checked').value === "price_desc";
      }, top), true);
      await page.evaluate(() => history.forward());
    }
    assert.deepEqual(catalogRequests(requests, before), []);

    // A deliberate reload is not a warm return; the server page still leads
    // to the previous catalog, even in browsers sharing the reload's document.
    await arrow.waitFor();
    await page.reload();
    await page.locator("body > main.product-page .product-back").click();
    await page.waitForURL(catalog);
    await page.locator("#catalog-page .card-open").first().waitFor();
    await page.waitForFunction((expected) => Math.abs(scrollY - expected) <= 1, top);
    await checkUnavailable(page, catalog, requests, "arrow");
    await page.reload();
    await checkUnavailable(page, catalog, requests, "browser");
    assert.deepEqual(errors, []);
    console.log("Ordinary returns reused the catalog; both returns from an unavailable item refreshed the list.");
  } finally {
    await browser.close();
  }
}

check().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
