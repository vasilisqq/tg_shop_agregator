import assert from "node:assert/strict";
import { test } from "node:test";
import {
  bindProductBack, catalogReturnPosition, recordProductDeparture, rememberCatalogClick, restoreCatalogDocument,
} from "../public/js/catalog-history.mjs";

const origin = "https://store.test";
const catalog = "/?sort=price_asc&size=M&ignored=1#catalog";
const fallback = "/?size=M&sort=price_asc";
const product = `${origin}/products/32dc54e6-afef-5abb-841f-7751b0780fa7?size=M&sort=price_asc`;

function browser(href, { entries, data = new Map(), type = "navigate", length = 2 } = {}) {
  const location = new URL(href, origin);
  return {
    location,
    data,
    scrollY: 1200,
    performance: { timeOrigin: Date.now(), getEntriesByType: () => [{ type }] },
    history: {
      length,
      state: { other: true },
      traversals: 0,
      back() { this.traversals++; },
      replaceState(state) { this.state = state; },
    },
    sessionStorage: {
      getItem: (key) => data.get(key) ?? null,
      setItem: (key, value) => data.set(key, value),
      removeItem: (key) => data.delete(key),
    },
    navigation: entries && {
      entries: () => entries,
      currentEntry: { ...entries.at(-1), index: entries.length - 1 },
    },
  };
}

function departure(entries) {
  const page = browser(catalog, { entries });
  const visit = rememberCatalogClick(product, page);
  assert.equal(page.data.size, 0, "a click alone doesn't publish a same-tab handoff");
  recordProductDeparture(visit, page);
  return page;
}

function backLink(href = fallback) {
  return Object.assign(new EventTarget(), { href: new URL(href, origin).href });
}

function click(link, options) {
  const event = Object.assign(new Event("click", { cancelable: true }), { button: 0, ...options });
  return link.dispatchEvent(event);
}

const catalogEntry = { key: "catalog", url: null };
const productEntry = { key: "product", url: product };

test("the arrow traverses the matching catalog entry even if its URL is hidden", () => {
  const source = departure([catalogEntry]);
  const entries = [catalogEntry, productEntry];
  const page = browser(product, { data: source.data, entries });
  const link = backLink();
  bindProductBack(link, page);
  for (const options of [{ button: 1 }, { ctrlKey: true }, { metaKey: true }, { shiftKey: true }, { altKey: true }]) {
    assert.equal(click(link, options), true, "modified clicks keep the normal link action");
  }
  assert.equal(page.history.traversals, 0);
  assert.equal(click(link), false);
  assert.equal(page.history.traversals, 1);
  assert.equal(page.data.size, 0);

  for (const type of ["back_forward", "reload"]) {
    const returned = browser(product, { entries, type });
    returned.history.state = page.history.state;
    const returnedLink = backLink();
    bindProductBack(returnedLink, returned);
    assert.equal(click(returnedLink), false);
    assert.equal(returned.history.traversals, 1);
  }
});

test("a same-tab navigation works without the Navigation API, and the handoff cannot be reused", () => {
  const { data } = departure();
  for (const handled of [true, false]) {
    const page = browser(product, { data });
    const link = backLink();
    bindProductBack(link, page);
    assert.equal(click(link), !handled);
    assert.equal(page.history.traversals, Number(handled));
  }
});

test("a direct visit keeps the ordinary catalog URL even when preceded by the catalog", () => {
  const page = browser(product, { entries: [catalogEntry, productEntry] });
  const link = backLink();
  bindProductBack(link, page);
  assert.equal(click(link), true);
  assert.equal(link.href, origin + fallback);
  assert.equal(page.history.traversals, 0);
});

test("an in-place product keeps its fallback link if the catalog filters changed before Forward", () => {
  const source = browser(catalog, { entries: [catalogEntry] });
  const page = browser(product, { entries: [catalogEntry, productEntry] });
  page.history.state = { catalogVisit: rememberCatalogClick(product, source) };
  let currentCatalog = source.location.href;
  const link = backLink();
  bindProductBack(link, page, () => currentCatalog);

  link.target = "_blank";
  assert.equal(click(link), true);
  link.target = "";
  link.hasAttribute = (name) => name === "download";
  assert.equal(click(link), true);
  delete link.hasAttribute;
  currentCatalog = new URL("/?size=S&sort=price_asc", origin).href;
  assert.equal(click(link), true);
  assert.equal(page.history.traversals, 0);
  currentCatalog = new URL(fallback, origin).href;
  assert.equal(click(link), false);
  assert.equal(page.history.traversals, 1);
});

test("a handoff for a different entry, product or filter set cannot trigger Back", () => {
  for (const [href, back, entries] of [
    [product, fallback, [{ ...catalogEntry, key: "other" }, productEntry]],
    [product, fallback, [{ ...catalogEntry, url: origin + "/?size=S&sort=price_asc" }, productEntry]],
    [product, "/?size=S&sort=price_asc", [catalogEntry, productEntry]],
    [`${product}#photo`, fallback, [catalogEntry, productEntry]],
  ]) {
    const { data } = departure([catalogEntry]);
    const page = browser(href, { entries, data });
    const link = backLink(back);
    bindProductBack(link, page);
    assert.equal(click(link), true);
    assert.equal(page.history.traversals, 0);
    assert.equal(data.size, 0);
  }
});

test("a later navigation or an isolated tab cannot claim a legacy handoff", () => {
  for (const length of [1, 2]) {
    const { data } = departure();
    const page = browser(product, { data, length });
    if (length === 2) page.performance.timeOrigin += 1000;
    const link = backLink();
    bindProductBack(link, page);
    assert.equal(click(link), true);
    assert.equal(page.history.traversals, 0);
  }
});

test("restricted storage leaves the back link working as a link", () => {
  const page = browser(product);
  Object.defineProperty(page, "sessionStorage", { get() { throw new Error("storage blocked"); } });
  const link = backLink();
  bindProductBack(link, page);
  assert.equal(click(link), true);
});

test("a cold history return restores only the position saved on that catalog URL", () => {
  const source = browser(catalog);
  rememberCatalogClick(product, source);
  assert.equal(source.history.state.other, true);
  assert.equal(catalogReturnPosition(source), null);

  const returned = browser(catalog, { type: "back_forward" });
  returned.history.state = source.history.state;
  assert.equal(catalogReturnPosition(returned), source.scrollY);
  returned.location.searchParams.set("size", "S");
  assert.equal(catalogReturnPosition(returned), null);
});

test("Back from a reloaded product can recover the catalog document and its scroll once", () => {
  const source = browser(catalog);
  rememberCatalogClick(product, source);
  const page = Object.assign(new EventTarget(), browser(product, { type: "reload" }));
  let reloads = 0;
  const reload = () => reloads++;
  page.location.reload = reload;
  restoreCatalogDocument(page);
  assert.equal(reloads, 0);

  // Some browsers keep the product document as they traverse to the catalog URL.
  page.location = Object.assign(new URL(catalog, origin), { reload });
  page.history.state = source.history.state;
  page.dispatchEvent(new Event("popstate"));
  page.dispatchEvent(new Event("pageshow"));
  assert.equal(reloads, 1);
  assert.equal(catalogReturnPosition(page), source.scrollY);
  assert.equal(catalogReturnPosition(page), null, "a later ordinary reload does not restore an old visit");
});
