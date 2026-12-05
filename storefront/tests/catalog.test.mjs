import assert from "node:assert/strict";
import { test } from "node:test";
import {
  DEFAULT_FILTERS, DEFAULT_REFINEMENTS, MAX_PRICE, MAX_QUERY_LENGTH, PAGE_SIZE,
  formatPrice, listingURL, productURL, readState, sortSizes, writeState,
} from "../public/js/catalog.mjs";

test("empty URLs start with the newest products, without a currency restriction", () => {
  assert.deepEqual(readState(new URLSearchParams()), DEFAULT_FILTERS);
  assert.equal(listingURL(DEFAULT_FILTERS), `/api/v1/products?limit=${PAGE_SIZE}&offset=0&sort=newest`);
});

test("API requests combine search and refinements and carry the next offset", () => {
  const state = readState(new URLSearchParams("q=Куртка&category=531&brand=A%26B&size=42&min=0&max=3500&sort=price_desc"));
  const url = new URL(listingURL(state, 16), "https://store.test");
  assert.deepEqual(Object.fromEntries(url.searchParams), {
    q: "Куртка", category_id: "531", brand: "A&B", size: "42", min_price: "0", max_price: "3500",
    sort: "price_desc", limit: String(PAGE_SIZE), offset: "16", currency: "RUB",
  });
});

test("price sorting and ranges explicitly select RUB, independently of each other", () => {
  assert.ok(listingURL({ ...DEFAULT_FILTERS, sort: "price_asc" }).endsWith("&currency=RUB"));
  assert.ok(listingURL({ ...DEFAULT_FILTERS, max: 0 }).endsWith("&max_price=0&currency=RUB"));
  assert.ok(!listingURL({ ...DEFAULT_FILTERS, q: "руб", brand: "Acme" }).includes("currency="));
});

test("saved size-only links and unavailable category IDs do not broaden the query", () => {
  const legacy = readState(new URLSearchParams("category=all&size=42"));
  assert.deepEqual(legacy, { ...DEFAULT_FILTERS, size: "42" });
  assert.equal(writeState(legacy).toString(), "size=42");
  assert.ok(listingURL(legacy).endsWith("&size=42"));
  const stale = readState(new URLSearchParams("category=888&brand=Past&size=S"));
  assert.equal(writeState(stale).toString(), "category=888&brand=Past&size=S");
});

test("invalid or oversized parameters do not become API errors", () => {
  const invalid = new URLSearchParams(`category=2147483648&brand=${"a".repeat(101)}&size=%00&min=8000&max=5&sort=constructor`);
  assert.deepEqual(readState(invalid), DEFAULT_FILTERS);
  const limited = readState(new URLSearchParams(`q=${"a".repeat(200)}&min=-1&max=9999999999999999`));
  assert.equal(limited.q.length, MAX_QUERY_LENGTH);
  assert.equal(limited.min, null);
  assert.equal(limited.max, null);
  assert.equal(readState(new URLSearchParams(`max=${MAX_PRICE}`)).max, MAX_PRICE);
});

test("URLs round-trip and clearing filters preserves search, sorting and other parameters", () => {
  const params = new URLSearchParams("campaign=1");
  const state = { ...DEFAULT_FILTERS, q: "тёмные", category: "13", brand: "A&B", size: "43", min: 0, max: 18_000, sort: "price_desc" };
  assert.deepEqual(readState(writeState(state, params)), state);
  const cleared = writeState({ ...state, ...DEFAULT_REFINEMENTS }, params);
  assert.deepEqual(readState(cleared), { ...DEFAULT_FILTERS, q: state.q, sort: state.sort });
  assert.equal(cleared.get("campaign"), "1");
});

test("product URLs have a UUID path and carry catalog selection back to the listing", () => {
  const id = "5915f772-62b8-4a3b-b39b-324cab33138a";
  assert.equal(productURL(id, DEFAULT_FILTERS), `/products/${id}`);
  const state = { ...DEFAULT_FILTERS, q: "Брюки", category: "12", size: "32" };
  const link = new URL(productURL(id, state), "https://store.test");
  assert.equal(link.pathname, `/products/${id}`);
  assert.deepEqual(readState(link.searchParams), state);
});

test("the UI orders provided category sizes without guessing which are clothing sizes", () => {
  assert.deepEqual(sortSizes(["32", "M", "42", "8", "XL", "S"]), ["S", "M", "XL", "8", "32", "42"]);
  assert.equal(formatPrice(18_500).replace(/\s/gu, " "), "18 500 ₽");
});
