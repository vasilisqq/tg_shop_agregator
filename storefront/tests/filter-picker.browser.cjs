// Optional browser regression: run with Playwright and the local demo available.
const assert = require("node:assert/strict");
const { chromium } = require("playwright");

const listings = ({ pathname, searchParams }) => pathname === "/api/v1/products" && searchParams.get("offset") === "0";
const activeOption = (picker) => picker.evaluate((element) =>
  document.getElementById(element.getAttribute("aria-activedescendant"))?.firstElementChild.textContent);

async function assertOptionMarks(option, { disabled = false, selected = false } = {}) {
  assert.equal(await option.locator(".option-unavailable").isVisible(), disabled, "mark only unavailable options");
  assert.equal(await option.locator(".option-check").isVisible(), selected, "keep the check on the selected option");
}

async function checkDialogFocus(browser, origin) {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
  try {
    await page.goto(origin);
    await page.locator(".card-open").first().waitFor();
    const filters = page.getByRole("button", { name: "Фильтры", exact: true });
    const dialog = page.getByRole("dialog", { name: "Фильтры" });
    const close = dialog.getByRole("button", { name: "Закрыть фильтры" });
    const assertFocus = async (button, outline, message) => {
      assert.deepEqual(await button.evaluate((element) => ({
        focused: element === document.activeElement,
        outline: getComputedStyle(element).outlineStyle,
      })), { focused: true, outline }, message);
    };

    // Model Safari's taps on buttons: let the click through without moving
    // native focus. Programmatic focus can then inherit the search field's ring.
    await page.evaluate(() => {
      document.addEventListener("mousedown", (event) => {
        if (event.target.closest("button")) event.preventDefault();
      }, true);
    });
    await page.locator("#search").focus();
    await filters.tap();
    await assertFocus(close, "none", "a tap opens the dialog without outlining the close button");
    await close.tap();
    await dialog.waitFor({ state: "hidden" });
    await assertFocus(filters, "none", "closing by tap restores focus without an outline");

    await filters.tap();
    await page.keyboard.press("Tab");
    await page.keyboard.press("Shift+Tab");
    await assertFocus(close, "solid", "keyboard navigation restores the outline in a touch-opened dialog");
    await page.keyboard.press("Escape");
    await dialog.waitFor({ state: "hidden" });
    await assertFocus(filters, "solid", "Escape restores visible focus to the opener");

    await page.keyboard.press("Enter");
    await assertFocus(close, "solid", "keyboard activation keeps visible focus on the close button");
    await dialog.getByRole("button", { name: "Применить" }).tap();
    await dialog.waitFor({ state: "hidden" });
    await assertFocus(filters, "none", "a tap can dismiss a keyboard-opened dialog without an outline");
  } finally {
    await page.close();
  }
}

async function checkDesktop(browser, origin) {
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
  try {
    const catalog = `${origin}/?q=e&sort=price_desc`;
    const loads = [];
    let facetLoads = 0;
    page.on("request", (request) => {
      const url = new URL(request.url());
      if (listings(url)) loads.push(url);
      if (url.pathname === "/api/v1/filters") facetLoads++;
    });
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
    const categoryChoice = (name) => dialog.getByRole("button", { name, exact: true });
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
    const trousers = categoryChoice("Брюки");
    assert.equal(await trousers.isVisible(), true);
    assert.equal(await trousers.isDisabled(), true);
    await assertOptionMarks(trousers, { disabled: true });
    await assertOptionMarks(categoryChoice("Все категории"), { selected: true });
    await trousers.click({ force: true });
    assert.equal(await trousers.evaluate((element) => {
      element.focus();
      return element === document.activeElement;
    }), false, "unavailable category names cannot receive keyboard focus");
    assert.equal(await category.locator(".category-value").textContent(), "Все категории");
    assert.equal(await categoryChoice("Верх").isDisabled(), true);
    await categoryChoice("Подкатегории: Верх").click();
    assert.equal(await categoryChoice("Худи").isVisible(), true);
    assert.equal(await categoryChoice("Худи").isDisabled(), true);
    await categoryChoice("Подкатегории: Обувь").click();
    assert.equal(await categoryChoice("Кроссовки").isEnabled(), true);
    await assertOptionMarks(categoryChoice("Кроссовки"));
    await categoryChoice("Обувь").click();
    await size.press("ArrowDown");
    assert.deepEqual((await sizeList.getByRole("option").allTextContents()).map((label) => label.trim()), ["Любой", "42", "43"]);
    await size.press("ArrowDown");
    assert.equal(await activeOption(size), "42");
    await size.press("Tab");
    assert.equal(await sizeList.isHidden(), true);
    assert.equal(await page.evaluate(() => document.activeElement.id), "min-price");
    assert.equal(await size.locator(".filter-value").textContent(), "Любой");

    await brand.click();
    await assertOptionMarks(selected(brandList), { selected: true });
    await size.click();
    assert.equal(await brandList.isHidden(), true);
    await sizeList.getByRole("option", { name: "42", exact: true }).click();
    assert.equal(await size.locator(".filter-value").textContent(), "42");
    await brand.click();
    await brandList.getByRole("option", { name: "Все бренды" }).click();
    await category.click();
    await trousers.click();
    assert.equal(await size.locator(".filter-value").textContent(), "Любой", "clear an incompatible size on a category change");
    await category.click();
    await categoryChoice("Обувь").click();
    await brand.press("ArrowDown");
    const disabledBrands = await brandList.getByRole("option", { disabled: true }).allTextContents();
    assert.deepEqual(disabledBrands.map((label) => label.trim()),
      ["Без бренда", "DISTRICT 09", "MUTE EDITION", "NULL FORM", "OBJECT SYSTEM"]);
    const disabledBrand = brandList.getByRole("option", { name: "OBJECT SYSTEM" });
    await assertOptionMarks(brandList.getByRole("option", { name: "Без бренда" }), { disabled: true });
    await disabledBrand.locator(".option-unavailable").click({ force: true });
    assert.equal(await brand.locator(".filter-value").textContent(), "Все бренды");
    await brand.press("o");
    assert.equal(await activeOption(brand), "Все бренды", "typeahead skips unavailable brands");
    await brand.press("ArrowDown");
    assert.equal(await activeOption(brand), "NORTH SIGNAL");
    await brand.press("End");
    assert.equal(await activeOption(brand), "NORTH SIGNAL");
    await brand.press("ArrowUp");
    assert.equal(await activeOption(brand), "Все бренды");
    await brand.press("n");
    await brand.press("Enter");
    assert.equal(await brand.locator(".filter-value").textContent(), "NORTH SIGNAL");
    await size.click();
    await sizeList.getByRole("option", { name: "42", exact: true }).click();
    assert.equal(page.url(), catalog);
    assert.equal(loads.length, 1, "do not load the catalog while editing draft filters");
    assert.equal(facetLoads, 1, "do not reload facets on draft changes");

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
    const trousers = page.getByRole("button", { name: "Брюки", exact: true });
    assert.equal(await trousers.isDisabled(), true);
    await assertOptionMarks(trousers, { disabled: true });
    await trousers.tap({ force: true });
    assert.equal(await page.locator(".category-value").textContent(), "Все категории");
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

    const brand = page.getByRole("combobox", { name: "Бренд" });
    await brand.tap();
    const inactive = list.getByRole("option", { name: "MUTE EDITION" });
    assert.equal(await inactive.isVisible(), true);
    assert.equal(await inactive.isDisabled(), true);
    await assertOptionMarks(inactive, { disabled: true });
    assert.equal(await list.evaluate((element) => element.scrollWidth > element.clientWidth), false);
    assert.equal(await inactive.evaluate((element) => getComputedStyle(element).cursor), "not-allowed");
    await inactive.tap({ force: true });
    assert.equal(await brand.locator(".filter-value").textContent(), "NORTH SIGNAL");
    assert.equal(await list.isVisible(), true);
  } finally {
    await page.close();
  }
}

async function checkSavedFilters(browser, origin) {
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 }, forcedColors: "active" });
  try {
    const filters = page.getByRole("button", { name: "Фильтры", exact: true });
    const category = page.locator("#filter-category");
    const choice = (name) => page.getByRole("button", { name, exact: true });
    const brand = page.getByRole("combobox", { name: "Бренд" });
    const brandList = page.getByRole("listbox", { name: "Бренд" });
    for (const [id, name, label] of [["11", "Кожанка", "MUTE EDITION"], ["888", null, "Past"]]) {
      const catalog = `${origin}/?${new URLSearchParams({ category: id, brand: label, size: "M" })}`;
      await page.goto(catalog);
      await page.locator("#empty").waitFor();
      await filters.click();
      await category.click();
      if (name) {
        assert.equal(await choice("Верхняя одежда").isEnabled(), true, "a parent includes its descendants");
        assert.equal(await choice("Тренч").isEnabled(), true, "the saved path is expanded");
        const expandedArrow = choice("Подкатегории: Верхняя одежда").locator(".category-chevron");
        assert.equal(await expandedArrow.evaluate((icon) => getComputedStyle(icon).stroke),
          await expandedArrow.evaluate((icon) => getComputedStyle(icon.parentElement).color),
          "the expanded arrow follows the forced-colors button text");
        assert.equal(await choice(name).isDisabled(), true);
        assert.equal(await choice(name).getAttribute("aria-current"), "true");
        await assertOptionMarks(choice(name), { disabled: true, selected: true });
      } else {
        assert.equal(await category.locator(".category-value").textContent(), "Недоступная категория");
        assert.equal(await choice("Верхняя одежда").isDisabled(), true);
      }
      await brand.press("ArrowDown");
      assert.equal(await activeOption(brand), "Все бренды");
      const savedBrand = brandList.getByRole("option", { name: label, selected: true });
      assert.equal(await savedBrand.isDisabled(), true);
      await assertOptionMarks(savedBrand, { disabled: true, selected: true });
      await choice("Применить").click();
      assert.equal(page.url(), catalog, "opening and applying must not broaden a saved combination");

      await filters.click();
      await category.click();
      await choice("Все категории").click();
      await brand.click();
      assert.equal(await savedBrand.isEnabled(), name !== null);
      await assertOptionMarks(savedBrand, { disabled: name === null, selected: true });
      await brandList.getByRole("option", { name: "Все бренды" }).click();
      await category.click();
      assert.equal(await choice("Верхняя одежда").isEnabled(), true);
      assert.equal(page.url(), catalog, "clearing in the dialog remains a draft");
    }
  } finally {
    await page.close();
  }
}

async function checkUnbranded(browser, origin) {
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
  try {
    const catalog = `${origin}/?${new URLSearchParams({ q: "худи", sort: "price_asc" })}`;
    const requests = [];
    page.on("request", (request) => {
      if (listings(new URL(request.url()))) requests.push(request);
    });
    await page.goto(catalog);
    const card = page.locator(".card-open").first();
    await card.waitFor();
    const filters = page.getByRole("button", { name: "Фильтры", exact: true });
    const category = page.locator("#filter-category");
    const choice = (name) => page.getByRole("button", { name, exact: true });
    const brand = page.getByRole("combobox", { name: "Бренд" });
    await filters.click();
    await brand.press("ArrowDown");
    await brand.press("ArrowDown");
    assert.equal(await activeOption(brand), "Без бренда");
    await brand.press("Enter");
    await category.click();
    assert.equal(await choice("Обувь").isDisabled(), true);
    await choice("Подкатегории: Верх").click();
    assert.equal(await choice("Худи").isEnabled(), true);
    assert.equal(await choice("Футболка").isDisabled(), true);
    await choice("Верх").click();
    await page.getByRole("combobox", { name: "Размер" }).click();
    await page.getByRole("option", { name: "XL", exact: true }).click();
    assert.equal(page.url(), catalog);
    assert.equal(requests.length, 1, "do not apply the unbranded draft automatically");

    const request = page.waitForRequest((entry) => listings(new URL(entry.url())));
    await choice("Применить").click();
    const params = new URL((await request).url()).searchParams;
    assert.deepEqual([params.get("category_id"), params.get("unbranded"), params.get("brand"), params.get("size"), params.get("q"), params.get("sort")],
      ["2", "1", null, "XL", "худи", "price_asc"]);
    await card.waitFor();
    assert.equal(new URL(await card.getAttribute("href"), origin).searchParams.get("unbranded"), "1");
    assert.match(await page.locator("#filter-summary").textContent(), /Без бренда/);

    await page.reload();
    await card.waitFor();
    await filters.click();
    await brand.click();
    const brandList = page.getByRole("listbox", { name: "Бренд" });
    const unbranded = brandList.getByRole("option", { name: "Без бренда", selected: true });
    assert.equal(await unbranded.isEnabled(), true);
    await assertOptionMarks(unbranded, { selected: true });
    await brand.press("Escape");
    await page.keyboard.press("Escape");
    await choice("Сбросить фильтры").click();
    assert.equal(page.url(), catalog, "reset removes the flag without changing search or sort");
  } finally {
    await page.close();
  }
}

async function check() {
  const origin = process.argv[2] ?? "http://127.0.0.1:8090";
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE });
  try {
    await checkDialogFocus(browser, origin);
    await checkDesktop(browser, origin);
    await checkTouch(browser, origin);
    await checkSavedFilters(browser, origin);
    await checkUnbranded(browser, origin);
    console.log("Filter dialog focus, unavailable option markers, and draft submission verified on desktop and touch.");
  } finally {
    await browser.close();
  }
}

check().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
