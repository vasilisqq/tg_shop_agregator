// Optional browser regression: run with Playwright and the local demo available.
const assert = require("node:assert/strict");
const { chromium } = require("playwright");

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
    const cards = page.locator(".card-open");
    await cards.first().waitFor();
    while (await page.locator("#feed-end").isVisible()) {
      const count = await cards.count();
      await page.evaluate(() => scrollTo(0, document.body.scrollHeight));
      await page.waitForFunction((length) => document.querySelectorAll(".card-open").length > length, count);
    }
    await page.waitForFunction(() => !document.querySelector(".cover-pending"));
    const card = cards.nth(5);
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
    const restarted = requests.slice(before).filter((request) => {
      const { pathname, search } = new URL(request.url());
      return request.isNavigationRequest() || ["/api/v1/products", "/api/v1/filters"].includes(pathname) || search === "?size=cover";
    });
    assert.deepEqual(restarted.map((request) => request.url()), []);

    // A deliberate reload is not a warm return; the server page still leads
    // to the previous catalog, even in browsers sharing the reload's document.
    await arrow.waitFor();
    await page.reload();
    await page.locator("body > main.product-page .product-back").click();
    await page.waitForURL(catalog);
    await page.locator("#catalog-page .card-open").first().waitFor();
    await page.waitForFunction((expected) => Math.abs(scrollY - expected) <= 1, top);
    assert.deepEqual(errors, []);
    console.log("Catalog retained across repeated Back/Forward without BFCache; cold reload fallback passed.");
  } finally {
    await browser.close();
  }
}

check().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
