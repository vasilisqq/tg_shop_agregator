import assert from "node:assert/strict";
import { statSync } from "node:fs";
import { test } from "node:test";
import { BRANDS, CATEGORIES, PRODUCTS } from "../public/js/data.mjs";
import {
  DEFAULT_FILTERS, DEFAULT_REFINEMENTS, MAX_QUERY_LENGTH, PAGE_SIZE, formatCount, formatPrice,
  matchCatalog, readState, sizesForCategory, writeState,
} from "../public/js/catalog.mjs";

const select = (filters) => matchCatalog({ ...DEFAULT_FILTERS, ...filters });
const ids = (products) => products.map((product) => product.id);

test("the demo has distinct and complete listings with local WebP sizes", () => {
  assert.equal(PRODUCTS.length, 12);
  assert.equal(new Set(ids(PRODUCTS)).size, PRODUCTS.length);
  for (const item of PRODUCTS) {
    assert.ok(Object.hasOwn(BRANDS, item.brand));
    assert.ok(item.category !== "all" && Object.hasOwn(CATEGORIES, item.category));
    assert.ok(item.categoryLabel.trim(), `missing category label for ${item.id}`);
    assert.ok(Number.isInteger(item.price) && item.price > 0);
    assert.ok(item.sizes.length && item.name && item.alt);
    for (const width of [320, 400, 640]) {
      const url = new URL(`../public/assets/photos/${item.photo}-${width}.webp`, import.meta.url);
      assert.ok(statSync(url).size > 0, `${item.photo} at ${width}px`);
    }
  }
});

test("finds search terms in any order across names, brand, category, and sizes", () => {
  assert.deepEqual(ids(select({ q: "  42 NORTH  кросс " })), ["011"]);
  assert.deepEqual(ids(select({ q: "КОЖАНАЯ null" })), ["012"]);
  assert.deepEqual(ids(select({ q: "обувь" })), ["011", "006"]);
  assert.deepEqual(ids(select({ q: "M" })), ["012", "010", "005"]);
  assert.deepEqual(ids(select({ q: "one size" })), ["009", "004", "002"]);
});

test("searches visible lot types without changing the category filters", () => {
  assert.deepEqual(ids(select({ q: "кожанка" })), ["012"]);
  assert.deepEqual(ids(select({ category: "outerwear", q: "кожанка" })), ["012"]);
  assert.deepEqual(ids(select({ category: "tops", q: "кожанка" })), []);
});

test("normalizes case, composed Unicode, punctuation and Russian ё", () => {
  assert.deepEqual(ids(select({ q: "чЕ\u0308РНАЯ/КОСУХА" })), ["012"]);
  assert.deepEqual(ids(select({ q: "ＮＵＬＬ — ФОРМА" })), []);
  assert.deepEqual(ids(select({ q: "ＮＵＬＬ — ＦＯＲＭ" })), ["012", "008", "004"]);
  assert.deepEqual(ids(select({ q: "?!" })), []);
  assert.deepEqual(ids(select({ q: "    " })), ids(select({})));
});

test("combines category, brand, size, search, and inclusive price boundaries", () => {
  const filters = { category: "outerwear", brand: "mute-edition", size: "M", min: 18500, max: 18500, q: "тренч" };
  assert.deepEqual(ids(select(filters)), ["010"]);
  assert.deepEqual(ids(select({ ...filters, size: "L" })), []);
  assert.deepEqual(ids(select({ ...filters, min: null, max: 18499 })), []);
});

test("offers only sizes from the chosen category, including numeric clothing sizes", () => {
  assert.deepEqual(sizesForCategory("all"), []);
  assert.deepEqual(sizesForCategory("outerwear"), ["S", "M"]);
  assert.deepEqual(sizesForCategory("tops"), ["M", "L", "XL"]);
  assert.deepEqual(sizesForCategory("bottoms"), ["S", "32", "34"]);
  assert.deepEqual(sizesForCategory("shoes"), ["42", "43"]);
  assert.deepEqual(sizesForCategory("accessories"), ["Единый"]);
});

test("sorts before pagination by recency and by price in both directions", () => {
  assert.deepEqual(ids(select({}).slice(0, PAGE_SIZE)), ["012", "011", "010", "009", "008", "007", "006", "005"]);
  const prices = select({ sort: "price_asc" }).map((item) => item.price);
  assert.deepEqual(prices, [...prices].sort((a, b) => a - b));
  assert.deepEqual(select({ sort: "price_desc" }).map((item) => item.price), [...prices].reverse());
});

test("invalid URL choices, ranks, range and overly long query are normalized", () => {
  const invalid = new URLSearchParams("category=toString&brand=__proto__&size=Unknown&min=8000&max=5&sort=constructor");
  assert.deepEqual(readState(invalid), DEFAULT_FILTERS);
  const limited = readState(new URLSearchParams(`q=${"a".repeat(200)}&min=-1&max=2000000`));
  assert.equal(limited.q.length, MAX_QUERY_LENGTH);
  assert.equal(limited.min, null);
  assert.equal(limited.max, null);
  assert.equal(readState(new URLSearchParams("max=0")).max, 0);
});

test("restores category and size links only when the size fits the category", () => {
  const trousers = readState(new URLSearchParams("category=bottoms&size=32"));
  assert.deepEqual(trousers, { ...DEFAULT_FILTERS, category: "bottoms", size: "32" });
  assert.deepEqual(ids(matchCatalog(trousers)), ["007"]);
  const shoes = readState(new URLSearchParams("category=shoes&size=M&sort=price_desc"));
  assert.deepEqual(shoes, { ...DEFAULT_FILTERS, category: "shoes", sort: "price_desc" });
  assert.deepEqual(ids(matchCatalog(shoes)), ["006", "011"]);
  assert.equal(readState(new URLSearchParams("category=bottoms&size=42")).size, "");
});

test("keeps legacy size-only links across categories", () => {
  const params = new URLSearchParams("size=M");
  const filters = readState(params);
  assert.deepEqual(filters, { ...DEFAULT_FILTERS, size: "M" });
  assert.deepEqual(ids(matchCatalog(filters)), ["012", "010", "005"]);
  assert.equal(writeState(filters, params).toString(), "size=M");
  assert.equal(readState(new URLSearchParams("category=all&size=42")).size, "42");
});

test("sharing and clearing filters preserve search, sorting, and unrelated URL parameters", () => {
  const params = new URLSearchParams("sample=1");
  const filters = { ...DEFAULT_FILTERS, q: "тёмные", category: "shoes", brand: "north-signal", size: "43", min: 0, max: 18000, sort: "price_desc" };
  assert.deepEqual(readState(writeState(filters, params)), filters);
  assert.deepEqual(readState(writeState({ ...filters, ...DEFAULT_REFINEMENTS }, params)), {
    ...DEFAULT_FILTERS, q: filters.q, sort: filters.sort,
  });
  assert.equal(params.get("sample"), "1");
  assert.equal(writeState({ ...DEFAULT_FILTERS, q: "  " }, params).toString(), "sample=1");
});

test("formats demo prices and result counts in Russian", () => {
  assert.equal(formatPrice(18500).replace(/\s/gu, " "), "18 500 ₽");
  assert.equal(formatCount(0), "0 позиций");
  assert.equal(formatCount(1), "1 позиция");
  assert.equal(formatCount(1, true), "1 позицию");
  assert.equal(formatCount(2), "2 позиции");
  assert.equal(formatCount(12), "12 позиций");
});
