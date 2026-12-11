import {
  DEFAULT_REFINEMENTS, MAX_PRICE, cleanQuery, formatPrice, listingURL, productURL,
  indexCategories, readState, sortSizes, writeState,
} from "./catalog.mjs";
import { catalogReturnPosition, discardProductVisit } from "./catalog-history.mjs";
import { createCategoryPicker } from "./category-picker.mjs?v=facet-availability";
import { createFilterPicker } from "./filter-picker.mjs?v=facet-availability";
import { createCoverLoader, json, waitUpTo } from "./loading.mjs";
import { bindProductNavigation } from "./product-navigation.mjs?v=product-lead";
import { bindPullRefresh } from "./pull-refresh.mjs?v=card-pull";
import { trackVisibleView } from "./storefront-stats.mjs";

const STARTUP_PRELOAD_BUDGET = 1200;
const LEAD_COVERS = 4;
const FEED_LOOKAHEAD = 640;
const UNBRANDED = Symbol("unbranded");
const UNBRANDED_LABEL = "Без бренда";

const byId = (id) => document.getElementById(id);
const search = byId("search");
const sortControl = byId("sort-control");
const grid = byId("items");
const productView = byId("product-view");
const status = byId("result-count");
const filterButton = byId("filter-button");
const filterReset = byId("filter-reset");
const filterDialog = byId("filter-dialog");
const filterForm = byId("filter-form");
const minField = byId("min-price");
const maxField = byId("max-price");
const apply = byId("apply-filters");
const cardTemplate = byId("card-template");
const tail = byId("feed-end");
const loadCover = createCoverLoader();
const optionTemplate = byId("filter-option-template");
const brandPicker = createFilterPicker(byId("filter-brand"), byId("brand-options"), optionTemplate, () => {
  updateCategoryAvailability();
  updateDraft();
});
const sizePicker = createFilterPicker(byId("filter-size"), byId("size-options"), optionTemplate, updateDraft);
const categoryPicker = createCategoryPicker(
  byId("filter-category"), byId("category-options"), byId("category-item-template"),
  (category) => {
    updateBrandAvailability();
    fillSize(category === "all" ? "" : sizePicker.value);
    updateDraft();
  },
);

let state = readState(new URLSearchParams(location.search));
let startup = true;
let feed;
let pullRequest;
let tailFrame;
let searchTimer;
let facets;
let facetStatus;
let facetRequest;
let catalogHref = location.href;
// Do not count a rebuilt catalog document as another open when going back.
let catalogTracked = performance.getEntriesByType("navigation")[0]?.type === "back_forward"
  || history.state?.catalogPosition?.restoreOnReload === true;
let returnTop = catalogReturnPosition();

const pull = bindPullRefresh(byId("catalog-feed"), byId("catalog-pull"), {
  canStart: () => !startup && productView.hidden && !filterDialog.open && !grid.hasAttribute("aria-busy"),
  refresh: refreshFromPull,
});

discardProductVisit();
// Do not keep reapplying the saved position if the buyer takes over before the feed catches up.
for (const event of ["wheel", "pointerdown", "keydown"]) {
  window.addEventListener(event, () => { returnTop = null; }, { passive: true });
}

minField.max = maxField.max = String(MAX_PRICE);

function setText(element, value) {
  if (element.textContent !== value) element.textContent = value;
}

function cardFor(item, filters) {
  // Keep preloaded image nodes in the active document when inserting them into a card.
  const card = document.importNode(cardTemplate.content.firstElementChild, true);
  const link = card.querySelector(".card-open");
  const category = item.category || "Объявление";
  const price = item.price || "Итоговая цена не указана";
  link.href = productURL(item.id, filters);
  link.textContent = category;
  link.setAttribute("aria-label", `Открыть карточку: ${[category, item.brand, price].filter(Boolean).join(", ")}`);
  const brand = card.querySelector(".card-brand");
  brand.textContent = item.brand ?? "";
  brand.hidden = !item.brand;
  card.querySelector(".card-sizes").textContent = item.size.join(" · ");
  card.querySelector(".card-price").textContent = price;
  if (item.price_change && !item.price) {
    const change = card.querySelector(".price-change");
    change.textContent = `Изменение: ${item.price_change}`;
    change.hidden = false;
  }
  if (item.sales.length) {
    const chips = card.querySelector(".sale-chips");
    for (const sale of item.sales) {
      const li = document.createElement("li");
      li.textContent = `Акция ${sale}`;
      chips.append(li);
    }
    chips.hidden = false;
  }
  return card;
}

function activeDetails() {
  const { category, brand, unbranded, size, min, max } = state;
  const details = [];
  if (category !== "all") {
    const path = facets?.categories.path(category).map(({ name }) => name).join(" › ");
    details.push(path || (facets ? "Недоступная категория" : "Категория"));
  }
  if (unbranded) details.push(UNBRANDED_LABEL);
  else if (brand) details.push(brand);
  if (size) details.push(size === "Единый" ? "Единый размер" : `Размер ${size}`);
  if (min !== null && max !== null) details.push(`${formatPrice(min)} — ${formatPrice(max)}`);
  else if (min !== null) details.push(`от ${formatPrice(min)}`);
  else if (max !== null) details.push(`до ${formatPrice(max)}`);
  return details;
}

function renderControls() {
  // WebKit resets autocomplete="off" inputs to their default value in the page cache.
  if (search.defaultValue !== state.q) search.defaultValue = state.q;
  if (search.value !== state.q) search.value = state.q;
  for (const option of sortControl.querySelectorAll('input[name="sort"]')) option.checked = option.value === state.sort;
  byId("search-clear").hidden = !state.q;
  // byId("search-shortcut").hidden = Boolean(state.q);
  const details = activeDetails();
  const summary = byId("filter-summary");
  filterReset.hidden = summary.hidden = details.length === 0;
  setText(summary, details.join(" · "));
}

function renderEmpty() {
  const narrowed = Boolean(state.q.trim() || activeDetails().length);
  const priceSort = state.sort !== "newest";
  const title = narrowed ? "Ничего не найдено" : priceSort ? "Нет товаров с ценой в рублях" : "Пока нет товаров";
  setText(byId("empty-title"), title);
  setText(byId("empty-text"), narrowed
    ? "Попробуйте другой запрос или сбросьте фильтры."
    : priceSort ? "Выберите «Новые», чтобы увидеть товары с другими ценами." : "Загляните сюда чуть позже.");
  byId("empty-reset").hidden = !narrowed;
  byId("empty").hidden = false;
  setText(status, title);
}

async function loadBatch(list, offset) {
  const { signal } = list.controller;
  const page = await json(listingURL(list.filters, offset), signal);
  if (signal.aborted) return null;
  const cards = [];
  const covers = [];
  for (const item of page.items) {
    if (list.ids.has(item.id)) continue;
    list.ids.add(item.id);
    const card = cardFor(item, list.filters);
    cards.push(card);
    const placeholder = card.querySelector(".photo-placeholder");
    if (!item.cover) {
      placeholder.hidden = false;
      continue;
    }
    placeholder.parentElement.classList.add("cover-pending");
    covers.push({ url: item.cover, placeholder });
  }
  const next = page.next_offset;
  return { cards, covers, nextOffset: Number.isInteger(next) && next > offset ? next : null };
}

function startCovers(list, batch, leading = false) {
  const { signal } = list.controller;
  return batch.covers.map(({ url, placeholder }, index) => {
    const priority = leading && index < LEAD_COVERS ? "high" : "auto";
    return loadCover(url, signal, priority).then((image) => {
      if (signal.aborted) return;
      placeholder.parentElement.classList.remove("cover-pending");
      if (image) placeholder.before(image);
      else {
        placeholder.textContent = "Фото недоступно";
        placeholder.hidden = false;
      }
    });
  });
}

function setTail(mode) {
  byId("feed-loading").hidden = mode !== "loading";
  byId("feed-error").hidden = mode !== "error";
}

function appendBatch(list, batch) {
  grid.append(...batch.cards);
  list.nextOffset = batch.nextOffset;
  tail.hidden = list.nextOffset === null;
  setTail("idle");
  const count = grid.childElementCount;
  if (!count && list.nextOffset === null) return renderEmpty();
  byId("empty").hidden = true;
  setText(status, count ? `Показано товаров: ${count}` : "");
}

function trackCatalogOpen() {
  if (catalogTracked) return;
  catalogTracked = true;
  trackVisibleView("catalog_open", () => productView.hidden && location.pathname === "/");
}

function restoreScroll(list) {
  if (returnTop === null) return;
  // Let the tail loader append more batches if the rebuilt grid is not yet tall
  // enough to reach the saved position.
  window.scrollTo(0, returnTop);
  if (window.scrollY >= returnTop - 1 || list.nextOffset === null) returnTop = null;
}

async function prepareNext(list) {
  if (list.nextOffset === null || list.pending || list.buffered || list.failed) return;
  list.pending = true;
  try {
    list.buffered = await loadBatch(list, list.nextOffset);
  } catch {
    list.failed = true;
  } finally {
    list.pending = false;
    if (list === feed) scheduleTail();
  }
}

function warmNext(list) {
  if (!productView.hidden) return;
  // Warm only the next listing response, not its off-screen images.
  const connection = navigator.connection;
  if (!connection?.saveData && !["slow-2g", "2g"].includes(connection?.effectiveType)) {
    void prepareNext(list);
  }
  scheduleTail();
}

function scheduleTail() {
  if (pullRequest || !productView.hidden || tailFrame !== undefined) return;
  tailFrame = requestAnimationFrame(() => {
    tailFrame = undefined;
    const list = feed;
    if (pullRequest || !productView.hidden || !list || tail.hidden
        || tail.getBoundingClientRect().top > window.innerHeight + FEED_LOOKAHEAD) return;
    if (list.buffered) {
      const batch = list.buffered;
      list.buffered = null;
      appendBatch(list, batch);
      restoreScroll(list);
      startCovers(list, batch);
      warmNext(list);
    } else if (list.failed) {
      setTail("error");
    } else {
      setTail("loading");
      void prepareNext(list);
    }
  });
}

async function loadFirst(list) {
  const filtersReady = startup ? loadFacets() : null;
  let shown = false;
  try {
    const batch = await loadBatch(list, 0);
    if (!batch) return;
    const covers = startCovers(list, batch, true);
    if (startup && batch.cards.length) {
      await waitUpTo(Promise.all([filtersReady, ...covers.slice(0, LEAD_COVERS)]), STARTUP_PRELOAD_BUDGET);
    }
    if (list === feed) {
      appendBatch(list, batch);
      shown = true;
    }
  } catch {
    if (list === feed) {
      byId("catalog-error").hidden = false;
      setText(status, "Не удалось загрузить каталог");
    }
  } finally {
    if (list === feed) {
      grid.removeAttribute("aria-busy");
      byId("loading").hidden = true;
      if (startup) {
        startup = false;
        byId("startup").hidden = true;
        for (const id of ["catalog-ui", "catalog-skip", "about"]) byId(id).hidden = false;
      }
      if (shown) trackCatalogOpen();
      restoreScroll(list);
      warmNext(list);
    }
  }
}

function syncURL() {
  if (location.pathname !== "/") return;
  const url = new URL(location.href);
  writeState(state, url.searchParams);
  if (url.href !== location.href) history.replaceState(history.state, "", url);
  catalogHref = location.href;
}

function newFeed() {
  return { filters: state, controller: new AbortController(), ids: new Set(), nextOffset: null };
}

function replaceFeed(list) {
  feed?.controller.abort();
  feed = list;
  grid.replaceChildren();
  for (const id of ["empty", "catalog-error", "feed-end"]) byId(id).hidden = true;
  setTail("idle");
}

function cancelPullRequest() {
  if (!pullRequest) return;
  pullRequest.list.controller.abort();
  setText(status, pullRequest.message);
  pullRequest = undefined;
  grid.removeAttribute("aria-busy");
}

async function refreshFromPull() {
  const list = newFeed();
  const request = pullRequest = { list, message: status.textContent };
  grid.setAttribute("aria-busy", "true");
  setText(status, "Обновляем каталог");
  try {
    // Keep the current cards and their covers in place until the first page arrives.
    const batch = await loadBatch(list, 0);
    if (!batch || pullRequest !== request) return;
    returnTop = window.scrollY > 0 ? window.scrollY : null;
    replaceFeed(list);
    appendBatch(list, batch);
    trackCatalogOpen();
    startCovers(list, batch, true);
    restoreScroll(list);
    if (!facets) void loadFacets();
  } catch {
    if (pullRequest !== request) return;
    setText(status, "Не удалось обновить каталог");
    return false;
  } finally {
    if (pullRequest === request) {
      pullRequest = undefined;
      grid.removeAttribute("aria-busy");
      if (list === feed) warmNext(list);
      else scheduleTail();
    }
  }
}

function refresh(typing = false) {
  pull.reset();
  cancelPullRequest();
  clearTimeout(searchTimer);
  const list = newFeed();
  replaceFeed(list);
  grid.setAttribute("aria-busy", "true");
  byId("loading").hidden = startup;
  setText(status, "Загружаем товары");
  const start = () => {
    syncURL();
    void loadFirst(list);
  };
  if (typing) searchTimer = setTimeout(start, 240);
  else start();
}

function changeFilters(patch, typing = false) {
  if (Object.entries(patch).every(([key, value]) => state[key] === value)) return;
  returnTop = null;
  state = { ...state, ...patch };
  renderControls();
  refresh(typing);
}

sortControl.addEventListener("change", ({ target }) => changeFilters({ sort: target.value }));
search.addEventListener("input", () => changeFilters({ q: cleanQuery(search.value) }, true));
search.addEventListener("change", syncURL);
byId("search-clear").addEventListener("click", () => {
  changeFilters({ q: "" });
  search.focus();
});
filterReset.addEventListener("click", () => {
  changeFilters(DEFAULT_REFINEMENTS);
  filterButton.focus({ preventScroll: true });
});
byId("empty-reset").addEventListener("click", () => {
  changeFilters({ q: "", ...DEFAULT_REFINEMENTS });
  search.focus();
});
byId("catalog-retry").addEventListener("click", () => {
  if (!facets) void loadFacets();
  refresh();
  search.focus({ preventScroll: true });
});
byId("feed-retry").addEventListener("click", () => {
  if (!feed?.failed) return;
  feed.failed = false;
  setTail("loading");
  grid.lastElementChild?.querySelector(".card-open").focus({ preventScroll: true });
  void prepareNext(feed);
});

bindProductNavigation({
  grid,
  view: productView,
  startup: byId("product-startup"),
  catalogHref: () => catalogHref,
  beforeProduct() {
    pull.setEnabled(false);
    cancelPullRequest();
    returnTop = null;
    if (filterDialog.open) filterDialog.close();
  },
  onCatalog({ unavailable, position }) {
    catalogHref = location.href;
    const next = readState(new URLSearchParams(location.search));
    const changed = writeState(next).toString() !== writeState(state).toString();
    if (changed) changeFilters(next);
    if (unavailable) {
      returnTop = position?.top > 0 ? position.top : null;
      if (!changed) refresh();
      if (!position?.focus?.isConnected) byId("catalog").focus({ preventScroll: true });
    }
    pull.setEnabled(true);
    scheduleTail();
  },
});

window.addEventListener("pageshow", () => {
  pull.setEnabled(productView.hidden);
  scheduleTail();
});
window.addEventListener("pagehide", () => {
  pull.setEnabled(false);
  cancelPullRequest();
});

if (typeof IntersectionObserver === "function") {
  const observer = new IntersectionObserver(scheduleTail, { rootMargin: `0px 0px ${FEED_LOOKAHEAD}px` });
  observer.observe(tail);
} else {
  window.addEventListener("scroll", scheduleTail, { passive: true });
  window.addEventListener("resize", scheduleTail);
}

byId("back-to-top").addEventListener("click", (event) => {
  if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  event.preventDefault();
  byId("catalog").focus({ preventScroll: true });
  const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)").matches;
  window.scrollTo({ top: 0, behavior: reduceMotion ? "auto" : "smooth" });
});

function availableValue(values, value) {
  return values.find((item) => item.toLowerCase() === value.toLowerCase());
}

function updateBrandAvailability() {
  if (!facets) return;
  const category = categoryPicker.value;
  const branch = facets.categories.get(category);
  // Older facet responses lack branch brands; an unknown category has no matches.
  const unrestricted = category === "all" || (branch && !branch.brands);
  const allowed = new Set(unrestricted ? facets.brands : branch?.brands);
  const hasUnbranded = category === "all" ? facets.hasUnbranded : branch?.has_unbranded;
  brandPicker.setAvailability((brand) => brand === UNBRANDED ? hasUnbranded : !brand || allowed.has(brand));
}

function updateCategoryAvailability() {
  if (!facets) return;
  const brand = brandPicker.value;
  if (brand === UNBRANDED) {
    categoryPicker.setAvailability((id) => facets.categories.get(id).has_unbranded);
    return;
  }
  const known = facets.brands.includes(brand);
  categoryPicker.setAvailability((id) => !brand || (
    known && (facets.categories.get(id).brands?.includes(brand) ?? true)
  ));
}

function fillSize(size, keepSaved = false) {
  const category = categoryPicker.value;
  const sizes = sortSizes(facets?.categories.get(category)?.sizes ?? []);
  if (category === "all") {
    sizePicker.reset([[size, size || "Сначала выберите категорию"]], size, true);
    return;
  }
  const choices = [["", sizes.length ? "Любой" : "Нет размеров"], ...sizes.map((value) => [value, value])];
  const available = availableValue(sizes, size);
  if (size && !available && keepSaved) choices.push([size, size]);
  const selected = available ?? (keepSaved ? size : "");
  sizePicker.reset(choices, selected, !facets || (!sizes.length && !selected));
}

function fillChoices({ category, brand, unbranded, size }) {
  categoryPicker.reset(facets?.categories, category);
  const brands = facets?.brands ?? [];
  const chosenBrand = availableValue(brands, brand);
  const brandOptions = [["", "Все бренды"], [UNBRANDED, UNBRANDED_LABEL], ...brands.map((value) => [value, value])];
  if (brand && !chosenBrand) brandOptions.push([brand, brand]);
  brandPicker.reset(brandOptions, unbranded ? UNBRANDED : chosenBrand ?? brand, !facets);
  updateBrandAvailability();
  updateCategoryAvailability();
  fillSize(size, true);
}

function readChoices() {
  const selected = brandPicker.value;
  const unbranded = selected === UNBRANDED;
  return {
    category: categoryPicker.value,
    brand: unbranded ? "" : selected,
    unbranded,
    size: sizePicker.value,
  };
}

function renderFacetStatus() {
  byId("filter-load").hidden = facetStatus === "ready";
  byId("filter-retry").hidden = facetStatus !== "error";
  setText(byId("filter-status"), facetStatus === "error" ? "Не удалось загрузить варианты фильтров." : "Загружаем варианты…");
}

function loadFacets() {
  if (facets || facetRequest) return facetRequest;
  facetStatus = "loading";
  renderFacetStatus();
  facetRequest = (async () => {
    try {
      const { categories, brands, has_unbranded } = await json("/api/v1/filters");
      facets = { categories: indexCategories(categories), brands, hasUnbranded: has_unbranded };
      facetStatus = "ready";
      if (filterDialog.open) fillChoices(readChoices());
      renderControls();
    } catch {
      facetStatus = "error";
    } finally {
      facetRequest = undefined;
      renderFacetStatus();
      updateDraft();
    }
  })();
  return facetRequest;
}

function updateDraft() {
  const min = minField.value === "" ? null : Number(minField.value);
  const max = maxField.value === "" ? null : Number(maxField.value);
  const minInvalid = !minField.validity.valid;
  const maxInvalid = !maxField.validity.valid;
  const reversed = min !== null && max !== null && min > max;
  const error = minInvalid || maxInvalid
    ? `Укажите целую сумму от ${formatPrice(0)} до ${formatPrice(MAX_PRICE)}.`
    : reversed ? "Цена «до» не может быть меньше цены «от»." : "";
  minField.setAttribute("aria-invalid", String(minInvalid || reversed));
  maxField.setAttribute("aria-invalid", String(maxInvalid || reversed));
  setText(byId("price-error"), error);
  apply.disabled = Boolean(error);
  if (error) return null;
  return { ...readChoices(), min, max };
}

function fillFilterForm(filters) {
  fillChoices(filters);
  minField.value = filters.min ?? "";
  maxField.value = filters.max ?? "";
  updateDraft();
}

function setFilterPointerFocus(fromPointer) {
  // Keep the native focus and its return target even when a tap inherits :focus-visible.
  document.documentElement.classList.toggle("filter-pointer-focus", fromPointer);
}

document.addEventListener("keydown", () => setFilterPointerFocus(false), { capture: true });
filterDialog.addEventListener("pointerdown", () => setFilterPointerFocus(true), { passive: true });
filterButton.addEventListener("click", (event) => {
  setFilterPointerFocus(event.detail > 0);
  fillFilterForm(state);
  filterButton.focus({ preventScroll: true });
  filterDialog.showModal();
  byId("filter-fields").scrollTop = 0;
});
filterForm.addEventListener("input", updateDraft);
byId("clear-draft").addEventListener("click", () => fillFilterForm(DEFAULT_REFINEMENTS));
byId("filter-retry").addEventListener("click", () => {
  void loadFacets();
  filterDialog.querySelector("[data-close]").focus({ preventScroll: true });
});
filterForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const patch = updateDraft();
  if (patch) {
    changeFilters(patch);
    filterDialog.close();
  }
});
filterDialog.querySelector("[data-close]").addEventListener("click", () => filterDialog.close());
filterDialog.addEventListener("click", (event) => {
  if (event.target !== filterDialog) return;
  const { left, right, top, bottom } = filterDialog.getBoundingClientRect();
  if (event.clientX < left || event.clientX > right || event.clientY < top || event.clientY > bottom) filterDialog.close();
});

renderControls();
refresh();
pull.setEnabled(true);
