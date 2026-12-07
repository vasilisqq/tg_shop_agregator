// Optional browser regression: run with Playwright and the local demo available.
const assert = require("node:assert/strict");
const { chromium } = require("playwright");

const listings = ({ pathname, searchParams }) => pathname === "/api/v1/products" && searchParams.get("offset") === "0";
const activeOption = (picker) => picker.evaluate((element) =>
  document.getElementById(element.getAttribute("aria-activedescendant"))?.firstElementChild.textContent);

async function checkDesktop(browser, origin) {
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
  try {
    const catalog = `${origin}/?q=e&sort=price_desc`;
    const loads = [];
    page.on("request", (request) => { if (listings(new URL(request.url()))) loads.push(request.url()); });
    await page.goto(catalog);
    const cards = page.locator(".card-open");
    await cards.first().waitFor();

    const filters = page.getByRole("button", { name: "Фильтры", exact: true });
    await filters.click();
    const dialog = page.getByRole("dialog", { name: "Фильтры" });
    const brand = dialog.getByRole("combobox", { name: "Бренд" });
    const size = dialog.getByRole("combobox", { name: "Размер" });
    const brandList = dialog.getByRole("listbox", { name: "Бренд" });
    const sizeList = dialog.getByRole("listbox", { name: "Размер" });
    const category = dialog.locator("#filter-category");
    const selected = (list) => list.getByRole("option", { selected: true });
    assert.equal(await size.isDisabled(), true);
    assert.equal(await size.locator(".filter-value").textContent(), "Сначала выберите категорию");

    await brand.press("ArrowDown");
    assert.equal(await activeOption(brand), "Все бренды");
    await brand.press("End");
    assert.equal(await activeOption(brand), "OBJECT SYSTEM");
    await brand.press("Home");
    await brand.press("n");
    await brand.press("o");
    assert.equal(await activeOption(brand), "NORTH SIGNAL");
    assert.equal((await selected(brandList).textContent()).trim(), "Все бренды");
    await brand.press("Escape");
    assert.equal(await brandList.isHidden(), true);
    assert.equal(await dialog.isVisible(), true);
    assert.equal(await brand.getAttribute("aria-activedescendant"), null);

    await brand.press("Space");
    await brand.press("n");
    await brand.press("o");
    await brand.press("Enter");
    assert.equal(await brand.locator(".filter-value").textContent(), "NORTH SIGNAL");
    await category.click();
    await dialog.getByRole("button", { name: "Обувь", exact: true }).click();
    await size.press("ArrowDown");
    assert.deepEqual((await sizeList.getByRole("option").allTextContents()).map((label) => label.trim()), ["Любой", "42", "43"]);
    await size.press("ArrowDown");
    assert.equal(await activeOption(size), "42");
    await size.press("Tab");
    assert.equal(await sizeList.isHidden(), true);
    assert.equal(await page.evaluate(() => document.activeElement.id), "min-price");
    assert.equal(await size.locator(".filter-value").textContent(), "Любой");

    await brand.click();
    assert.equal(await selected(brandList).getAttribute("aria-selected"), "true");
    assert.equal(await selected(brandList).locator("svg").evaluate((icon) => getComputedStyle(icon).visibility), "visible");
    await size.click();
    assert.equal(await brandList.isHidden(), true);
    await sizeList.getByRole("option", { name: "42", exact: true }).click();
    assert.equal(await size.locator(".filter-value").textContent(), "42");
    await category.click();
    await dialog.getByRole("button", { name: "Брюки", exact: true }).click();
    assert.equal(await size.locator(".filter-value").textContent(), "Любой", "clear an incompatible size on a category change");
    await category.click();
    await dialog.getByRole("button", { name: "Обувь", exact: true }).click();
    await size.click();
    await sizeList.getByRole("option", { name: "42", exact: true }).click();
    assert.equal(page.url(), catalog);
    assert.equal(loads.length, 1, "do not load the catalog while editing draft filters");

    const request = page.waitForRequest((entry) => listings(new URL(entry.url())));
    await dialog.getByRole("button", { name: "Применить" }).click();
    const params = new URL((await request).url()).searchParams;
    assert.deepEqual([params.get("category_id"), params.get("brand"), params.get("size"), params.get("q"), params.get("sort")],
      ["4", "NORTH SIGNAL", "42", "e", "price_desc"]);
    await cards.first().waitFor();
    assert.equal(await cards.count(), 1);

    await filters.click();
    await dialog.getByRole("button", { name: "Очистить" }).click();
    assert.equal(await size.isDisabled(), true);
    await dialog.getByRole("button", { name: "Закрыть фильтры" }).click();
    await filters.click();
    assert.equal(await brand.locator(".filter-value").textContent(), "NORTH SIGNAL");
    assert.equal(await size.locator(".filter-value").textContent(), "42");
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "Сбросить фильтры" }).click();
    assert.equal(page.url(), catalog, "reset retains search and sort");
  } finally {
    await page.close();
  }
}

async function checkTouch(browser, origin) {
  const page = await browser.newPage({ viewport: { width: 320, height: 480 }, isMobile: true, hasTouch: true });
  try {
    await page.route((url) => url.pathname === "/api/v1/filters", async (route) => {
      const response = await route.fetch();
      const facets = await response.json();
      for (let i = 1; i <= 24; i++) facets.brands.push(`Марка ${i}`);
      await route.fulfill({ json: facets });
    });
    await page.goto(`${origin}/?size=42`);
    await page.locator(".card-open").first().waitFor();
    await page.getByRole("button", { name: "Фильтры", exact: true }).tap();
    const size = page.getByRole("combobox", { name: "Размер" });
    assert.equal(await size.isDisabled(), true);
    assert.equal(await size.locator(".filter-value").textContent(), "42", "preserve a size-only link");

    await page.getByRole("combobox", { name: "Бренд" }).tap();
    const list = page.getByRole("listbox", { name: "Бренд" });
    const apply = page.getByRole("button", { name: "Применить" });
    const bounds = await list.boundingBox();
    const applyBounds = await apply.boundingBox();
    assert.ok(bounds.height < 200 && bounds.y + bounds.height < applyBounds.y);
    assert.ok(applyBounds.y + applyBounds.height <= 480);
    const cdp = await page.context().newCDPSession(page);
    const touch = (type, ...touchPoints) => cdp.send("Input.dispatchTouchEvent", { type, touchPoints });
    const x = bounds.x + 60;
    const y = bounds.y + 120;
    await touch("touchStart", { x, y });
    for (const distance of [18, 34, 57, 75, 96]) await touch("touchMove", { x, y: y - distance });
    await touch("touchEnd");
    await page.waitForFunction(() => document.getElementById("brand-options").scrollTop > 40);

    await list.getByRole("option", { name: "NORTH SIGNAL", exact: true }).tap();
    assert.equal(await list.isHidden(), true);
    await apply.tap();
    await page.waitForURL((url) => url.searchParams.get("brand") === "NORTH SIGNAL");
    assert.equal(new URL(page.url()).searchParams.get("size"), "42");
    assert.equal(new URL(page.url()).searchParams.has("category"), false);

    await page.getByRole("button", { name: "Фильтры", exact: true }).tap();
    await page.locator("#filter-category").tap();
    await page.getByRole("button", { name: "Обувь", exact: true }).tap();
    await size.tap();
    const sizes = page.getByRole("listbox", { name: "Размер" });
    const last = sizes.getByRole("option", { name: "43", exact: true });
    const row = await last.boundingBox();
    const fields = await page.locator("#filter-fields").boundingBox();
    assert.ok(row.y + row.height <= fields.y + fields.height + 1, "the sticky footer does not clip an opened size list");
    assert.equal(await size.evaluate((element) => getComputedStyle(element).webkitTapHighlightColor), "rgba(0, 0, 0, 0)");
    await last.tap();
    assert.equal(await size.locator(".filter-value").textContent(), "43");
  } finally {
    await page.close();
  }
}

async function check() {
  const origin = process.argv[2] ?? "http://127.0.0.1:8090";
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE });
  try {
    await checkDesktop(browser, origin);
    await checkTouch(browser, origin);
    console.log("Custom brand and size pickers work with keyboard and touch without changing when filters apply.");
  } finally {
    await browser.close();
  }
}

check().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
