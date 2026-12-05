import { BRANDS, CATEGORIES, PRODUCTS } from "./data.mjs";

export const MAX_QUERY_LENGTH = 100;
export const MAX_PRICE = 1_000_000;
export const PAGE_SIZE = 8;

export const DEFAULT_REFINEMENTS = Object.freeze({
  category: "all",
  brand: "",
  size: "",
  min: null,
  max: null,
});

export const DEFAULT_FILTERS = Object.freeze({
  q: "",
  ...DEFAULT_REFINEMENTS,
  sort: "newest",
});

const filterKeys = Object.keys(DEFAULT_FILTERS);
const num = new Intl.NumberFormat("ru-RU");
const plural = new Intl.PluralRules("ru-RU");
const sizeOrder = ["XS", "S", "M", "L", "XL", "XXL"];
const sizeRank = (size) => (sizeOrder.includes(size) ? sizeOrder.indexOf(size) : sizeOrder.length);

function collectSizes(products) {
  return [...new Set(products.flatMap((product) => product.sizes))].sort(
    (a, b) => sizeRank(a) - sizeRank(b) || a.localeCompare(b, "ru", { numeric: true }),
  );
}

const allSizes = collectSizes(PRODUCTS);

export function sizesForCategory(category) {
  if (category === DEFAULT_REFINEMENTS.category) return [];
  return collectSizes(PRODUCTS.filter((product) => product.category === category));
}

function fold(value) {
  return value.normalize("NFKC").toLowerCase().replaceAll("ё", "е").replace(/[^\p{L}\p{N}]+/gu, " ").trim();
}

const sizeTerms = new Set(allSizes.map(fold));
const newest = PRODUCTS.map((product) => ({
  product,
  searchText: fold([
    product.name,
    BRANDS[product.brand],
    CATEGORIES[product.category],
    product.categoryLabel,
    product.keywords,
    ...product.sizes,
    product.sizes.includes("Единый") ? "one size универсальный" : "",
  ].join(" ")),
  sizes: new Set(product.sizes.map(fold)),
})).sort((a, b) => b.product.publishedAt.localeCompare(a.product.publishedAt) || b.product.id.localeCompare(a.product.id));

// Keep newest-first order for equal prices and do this work only once.
const order = {
  newest,
  price_asc: [...newest].sort((a, b) => a.product.price - b.product.price),
  price_desc: [...newest].sort((a, b) => b.product.price - a.product.price),
};

export function matchCatalog({ q, category, brand, size, min, max, sort }) {
  const text = fold(q);
  if (!text && q.trim()) return [];
  const terms = text ? text.split(" ") : [];
  return order[sort].filter((entry) => {
    const item = entry.product;
    return (category === "all" || item.category === category)
      && (!brand || item.brand === brand)
      && (!size || item.sizes.includes(size))
      && (min === null || item.price >= min)
      && (max === null || item.price <= max)
      && terms.every((term) => sizeTerms.has(term) ? entry.sizes.has(term) : entry.searchText.includes(term));
  }).map(({ product }) => product);
}

function parsePrice(value) {
  return /^\d{1,7}$/.test(value ?? "") && Number(value) <= MAX_PRICE ? Number(value) : null;
}

export function readState(params) {
  const categoryKey = params.get("category");
  const category = Object.hasOwn(CATEGORIES, categoryKey) ? categoryKey : DEFAULT_REFINEMENTS.category;
  const brand = params.get("brand");
  const size = params.get("size");
  const sort = params.get("sort");
  // Keep older size-only links working without offering a mixed size list in the dialog.
  const validSizes = category === DEFAULT_REFINEMENTS.category ? allSizes : sizesForCategory(category);
  let min = parsePrice(params.get("min"));
  let max = parsePrice(params.get("max"));
  if (min !== null && max !== null && min > max) min = max = null;
  return {
    q: (params.get("q") ?? "").trim().slice(0, MAX_QUERY_LENGTH),
    category,
    brand: Object.hasOwn(BRANDS, brand) ? brand : "",
    size: validSizes.includes(size) ? size : "",
    min,
    max,
    sort: Object.hasOwn(order, sort) ? sort : DEFAULT_FILTERS.sort,
  };
}

export function writeState(state, params) {
  for (const key of filterKeys) {
    const value = key === "q" ? state.q.trim() : state[key];
    if (value === DEFAULT_FILTERS[key]) params.delete(key);
    else params.set(key, String(value));
  }
  return params;
}

export const formatPrice = (price) => `${num.format(price)}\u00a0₽`;

export function formatCount(count, accusative = false) {
  const form = plural.select(count);
  const noun = form === "one" ? (accusative ? "позицию" : "позиция") : form === "few" ? "позиции" : "позиций";
  return `${num.format(count)} ${noun}`;
}
