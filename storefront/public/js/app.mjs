import { BRANDS, CATEGORIES } from "./data.mjs";
import {
  DEFAULT_REFINEMENTS, MAX_PRICE, MAX_QUERY_LENGTH, PAGE_SIZE,
  formatCount, formatPrice, matchCatalog, readState, sizesForCategory, writeState,
} from "./catalog.mjs";

const byId = (id) => document.getElementById(id);
const search = byId("search");
const sortControl = byId("sort-control");
const sortOptions = sortControl.querySelectorAll('input[name="sort"]');
const grid = byId("items");
const resultCount = byId("result-count");
const filterSummary = byId("filter-summary");
const filterButton = byId("filter-button");
const filterReset = byId("filter-reset");
const filterNumber = byId("filter-number");
const searchClear = byId("search-clear");
const searchShortcut = byId("search-shortcut");
const empty = byId("empty");
const moreRow = byId("more-row");
const moreLabel = byId("more-label");
const cardTemplate = byId("card-template");
const filterDialog = byId("filter-dialog");
const productDialog = byId("product-dialog");
const productPhoto = byId("product-photo");
const photoDialog = byId("photo-dialog");
const fullscreenPhoto = byId("fullscreen-photo");
const filterForm = byId("filter-form");
const filterFields = byId("filter-fields");
const categoryField = byId("filter-category");
const brandField = byId("filter-brand");
const sizeField = byId("filter-size");
const minField = byId("min-price");
const maxField = byId("max-price");
const priceError = byId("price-error");
const apply = byId("apply-filters");
const photoSizes = "(min-width: 1440px) 316px, (min-width: 1100px) 22vw, (min-width: 700px) 30vw, 46vw";

let state = readState(new URLSearchParams(location.search));
let matches = matchCatalog(state);
let visibleLimit = PAGE_SIZE;
let renderedIds = "";
let urlTimer;
let openedProduct;
const cards = new Map();

function setChoices(field, choices) {
  field.replaceChildren(...choices.map(([value, caption]) => new Option(caption, value)));
}

setChoices(categoryField, Object.entries(CATEGORIES));
setChoices(brandField, [["", "Все бренды"], ...Object.entries(BRANDS)]);
minField.max = maxField.max = String(MAX_PRICE);
search.maxLength = MAX_QUERY_LENGTH;

function writePhoto(image, item, sizes) {
  const base = `assets/photos/${item.photo}`;
  image.alt = item.alt;
  image.sizes = sizes;
  image.srcset = `${base}-320.webp 320w, ${base}-400.webp 400w, ${base}-640.webp 640w`;
  image.src = `${base}-320.webp`;
}

function showPhoto(frame, item, sizes) {
  if (frame.dataset.product === item.id) return;
  const image = new Image(640, 800);
  image.decoding = "async";
  writePhoto(image, item, sizes);
  frame.replaceChildren(image);
  frame.dataset.product = item.id;
}

function updateText(element, value) {
  if (element.textContent !== value) element.textContent = value;
}

function cardFor(item) {
  if (cards.has(item.id)) return cards.get(item.id).element;
  const card = cardTemplate.content.firstElementChild.cloneNode(true);
  const trigger = card.querySelector(".card-open");
  const brand = BRANDS[item.brand];
  const price = formatPrice(item.price);
  trigger.dataset.product = item.id;
  trigger.textContent = item.categoryLabel;
  trigger.setAttribute("aria-label", `Открыть карточку: ${item.categoryLabel}, ${brand}, ${price}`);
  card.querySelector(".card-brand").textContent = brand;
  card.querySelector(".card-sizes").textContent = item.sizes.join(" · ");
  card.querySelector(".card-price").textContent = price;
  writePhoto(card.querySelector("img"), item, photoSizes);
  cards.set(item.id, { element: card, item });
  return card;
}

function activeDetails() {
  const { category, brand, size, min, max } = state;
  const details = [];
  if (category !== DEFAULT_REFINEMENTS.category) details.push(CATEGORIES[category]);
  if (brand) details.push(BRANDS[brand]);
  if (size) details.push(size === "Единый" ? "Единый размер" : `Размер ${size}`);
  if (min !== null && max !== null) details.push(`${formatPrice(min)} — ${formatPrice(max)}`);
  else if (min !== null) details.push(`от ${formatPrice(min)}`);
  else if (max !== null) details.push(`до ${formatPrice(max)}`);
  return details;
}

function render() {
  if (search.value !== state.q) search.value = state.q;
  for (const option of sortOptions) option.checked = option.value === state.sort;
  searchClear.hidden = !state.q;
  searchShortcut.hidden = Boolean(state.q);
  const details = activeDetails();
  filterReset.hidden = filterNumber.hidden = filterSummary.hidden = details.length === 0;
  updateText(filterNumber, String(details.length));
  updateText(filterSummary, details.join(" · "));
  updateText(resultCount, formatCount(matches.length));

  const visible = matches.slice(0, visibleLimit);
  const ids = visible.map(({ id }) => id).join(",");
  if (ids !== renderedIds) {
    // Reuse the same cards and images when a search is narrowed or cleared.
    grid.replaceChildren(...visible.map(cardFor));
    renderedIds = ids;
  }
  empty.hidden = matches.length !== 0;
  const remaining = matches.length - visible.length;
  moreRow.hidden = remaining <= 0;
  if (remaining > 0) updateText(moreLabel, `Показать ещё ${Math.min(remaining, PAGE_SIZE)}`);
}

function syncURL() {
  clearTimeout(urlTimer);
  const url = new URL(location.href);
  writeState(state, url.searchParams);
  if (url.href !== location.href) history.replaceState(history.state, "", url);
}

function changeFilters(patch, typing = false) {
  if (Object.entries(patch).every(([key, value]) => state[key] === value)) return;
  state = { ...state, ...patch };
  matches = matchCatalog(state);
  visibleLimit = PAGE_SIZE;
  render();
  if (typing) {
    clearTimeout(urlTimer);
    urlTimer = setTimeout(syncURL, 220);
  } else {
    syncURL();
  }
}

sortControl.addEventListener("change", ({ target }) => changeFilters({ sort: target.value }));
search.addEventListener("input", () => changeFilters({ q: search.value }, true));
search.addEventListener("change", syncURL);
searchClear.addEventListener("click", () => {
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
byId("more").addEventListener("click", () => {
  const next = grid.children.length;
  visibleLimit += PAGE_SIZE;
  render();
  grid.children[next]?.querySelector(".card-open").focus();
});
byId("back-to-top").addEventListener("click", (event) => {
  if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  event.preventDefault();
  byId("catalog").focus({ preventScroll: true });
  const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)").matches;
  window.scrollTo({ top: 0, behavior: reduceMotion ? "auto" : "smooth" });
});

window.addEventListener("popstate", () => {
  clearTimeout(urlTimer);
  state = readState(new URLSearchParams(location.search));
  matches = matchCatalog(state);
  visibleLimit = PAGE_SIZE;
  render();
});

document.addEventListener("keydown", (event) => {
  if (event.key !== "/" || event.altKey || event.ctrlKey || event.metaKey || event.isComposing) return;
  if (document.querySelector("dialog[open]") || event.target.closest("input:not([type=radio]), textarea, [contenteditable]")) return;
  event.preventDefault();
  search.focus();
});

function fillSizeField(size) {
  const category = categoryField.value;
  const sizes = sizesForCategory(category);
  sizeField.disabled = sizes.length === 0;
  if (category === DEFAULT_REFINEMENTS.category) {
    // Display a legacy size-only selection without letting users pick a new size here.
    setChoices(sizeField, [[size, size || "Сначала выберите категорию"]]);
  } else {
    setChoices(sizeField, [["", sizes.length ? "Любой" : "Нет размеров"], ...sizes.map((value) => [value, value])]);
    sizeField.value = sizes.includes(size) ? size : "";
  }
}

function fillFilterForm(filters) {
  categoryField.value = filters.category;
  brandField.value = filters.brand;
  fillSizeField(filters.size);
  minField.value = filters.min ?? "";
  maxField.value = filters.max ?? "";
  updateDraft();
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
  updateText(priceError, error);
  apply.disabled = Boolean(error);
  if (error) return null;
  return { category: categoryField.value, brand: brandField.value, size: sizeField.value, min, max };
}

filterButton.addEventListener("click", () => {
  fillFilterForm(state);
  filterButton.focus({ preventScroll: true });
  filterDialog.showModal();
  filterFields.scrollTop = 0;
});
categoryField.addEventListener("change", () => {
  fillSizeField(categoryField.value === DEFAULT_REFINEMENTS.category ? "" : sizeField.value);
});
filterForm.addEventListener("input", updateDraft);
byId("clear-draft").addEventListener("click", () => fillFilterForm(DEFAULT_REFINEMENTS));
filterForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const patch = updateDraft();
  if (patch) {
    changeFilters(patch);
    filterDialog.close();
  }
});

function openProduct(item) {
  updateText(byId("product-category"), item.categoryLabel);
  updateText(byId("product-title"), BRANDS[item.brand]);
  updateText(byId("product-price"), formatPrice(item.price));
  updateText(byId("product-measures"), item.measures ?? "");
  byId("product-sizes").replaceChildren(...item.sizes.map((size) => {
    const chip = document.createElement("li");
    chip.textContent = size;
    return chip;
  }));
  byId("product-sizes-row").hidden = !item.sizes.length;
  byId("product-measures-row").hidden = !item.measures;
  byId("product-specs").hidden = !item.sizes.length && !item.measures;
  showPhoto(productPhoto, item, "(max-width: 699px) calc(60vw - 32px), 280px");
  openedProduct = item;
  productDialog.showModal();
  productDialog.scrollTop = 0;
}

grid.addEventListener("click", ({ target }) => {
  const trigger = target.closest("button[data-product]");
  if (trigger) openProduct(cards.get(trigger.dataset.product).item);
});

byId("expand-photo").addEventListener("click", () => {
  showPhoto(fullscreenPhoto, openedProduct, "(min-aspect-ratio: 4/5) 80dvh, 100vw");
  photoDialog.showModal();
});

for (const dialog of [filterDialog, productDialog, photoDialog]) {
  dialog.querySelector("[data-close]").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", (event) => {
    if (event.target !== dialog) return;
    const { left, right, top, bottom } = dialog.getBoundingClientRect();
    if (event.clientX < left || event.clientX > right || event.clientY < top || event.clientY > bottom) dialog.close();
  });
}

render();
byId("catalog-ui").hidden = false;
