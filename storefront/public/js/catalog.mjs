export const MAX_QUERY_LENGTH = 100;
export const MAX_PRICE = 999_999_999_999_999;
export const PAGE_SIZE = 12;

export const DEFAULT_REFINEMENTS = Object.freeze({
  category: "all",
  brand: "",
  unbranded: false,
  size: "",
  min: null,
  max: null,
});

export const DEFAULT_FILTERS = Object.freeze({ q: "", ...DEFAULT_REFINEMENTS, sort: "newest" });

const keys = Object.keys(DEFAULT_FILTERS);
const sorts = new Set(["newest", "price_asc", "price_desc"]);
const numbers = new Intl.NumberFormat("ru-RU");
const collator = new Intl.Collator("ru", { numeric: true, sensitivity: "base" });
const sizesFirst = ["XXS", "XS", "S", "M", "L", "XL", "XXL", "XXXL"];
const sizeRank = (size) => {
  const rank = sizesFirst.indexOf(size.toUpperCase());
  return rank < 0 ? sizesFirst.length : rank;
};

export const sortSizes = (sizes) => [...sizes].sort((a, b) => sizeRank(a) - sizeRank(b) || collator.compare(a, b));
export const cleanQuery = (value) => value.replaceAll("\0", "").slice(0, MAX_QUERY_LENGTH);

export function indexCategories(categories) {
  const byId = new Map();
  const byParent = new Map();
  const parentOf = (category) => category.parent_id == null ? "all" : String(category.parent_id);
  for (const category of categories) {
    byId.set(String(category.id), category);
    const parent = parentOf(category);
    if (!byParent.has(parent)) byParent.set(parent, []);
    byParent.get(parent).push(category);
  }
  return {
    get: (id) => byId.get(id),
    children: (id) => byParent.get(id) ?? [],
    path(id) {
      const path = [];
      const seen = new Set();
      for (let category = byId.get(id); category; category = byId.get(parentOf(category))) {
        if (seen.has(category.id)) return [];
        seen.add(category.id);
        path.push(category);
        if (parentOf(category) === "all") return path.reverse();
      }
      return [];
    },
  };
}

function readText(value, maxLength) {
  const text = (value ?? "").trim();
  return text.includes("\0") || [...text].length > maxLength ? "" : text;
}

function parsePrice(value) {
  return /^\d{1,15}$/.test(value ?? "") ? Number(value) : null;
}

export function readState(params) {
  const category = params.get("category");
  const brand = readText(params.get("brand"), 100);
  const sort = params.get("sort");
  let min = parsePrice(params.get("min"));
  let max = parsePrice(params.get("max"));
  if (min !== null && max !== null && min > max) min = max = null;
  return {
    q: cleanQuery((params.get("q") ?? "").trim()),
    category: /^[1-9]\d{0,9}$/.test(category ?? "") && Number(category) <= 2_147_483_647 ? category : "all",
    brand,
    unbranded: !brand && params.get("unbranded") === "1",
    // Keep saved size-only links; the filter dialog doesn't offer new size choices without a category.
    size: readText(params.get("size"), 32),
    min,
    max,
    sort: sorts.has(sort) ? sort : DEFAULT_FILTERS.sort,
  };
}

export function writeState(state, params = new URLSearchParams()) {
  for (const key of keys) {
    const value = key === "q" ? state.q.trim() : state[key];
    if (value === DEFAULT_FILTERS[key]) params.delete(key);
    else params.set(key, key === "unbranded" ? "1" : String(value));
  }
  return params;
}

export function listingURL(state, offset = 0) {
  const { q, category, brand, unbranded, size, min, max, sort } = state;
  const params = new URLSearchParams({ limit: PAGE_SIZE, offset, sort });
  if (q.trim()) params.set("q", q.trim());
  if (category !== "all") params.set("category_id", category);
  if (brand) params.set("brand", brand);
  else if (unbranded) params.set("unbranded", "1");
  if (size) params.set("size", size);
  if (min !== null) params.set("min_price", min);
  if (max !== null) params.set("max_price", max);
  if (sort !== "newest" || min !== null || max !== null) params.set("currency", "RUB");
  return `/api/v1/products?${params}`;
}

export function productURL(id, state) {
  const params = writeState(state).toString();
  return `/products/${encodeURIComponent(id)}${params ? `?${params}` : ""}`;
}

export const formatPrice = (price) => `${numbers.format(price)}\u00a0₽`;
