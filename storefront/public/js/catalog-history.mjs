import { readState, writeState } from "./catalog.mjs";

const VISIT_KEY = "storefront:catalog-visit";
const VISIT_WINDOW = 30_000;

export function isPlainLinkClick(event, link) {
  return !event.defaultPrevented && event.button === 0
    && !event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey
    && (!link?.target || link.target.toLowerCase() === "_self") && !link?.hasAttribute?.("download");
}

function navigationType(page) {
  return page.performance.getEntriesByType("navigation")[0]?.type;
}

function updateHistory(page, state) {
  try {
    page.history.replaceState({ ...page.history.state, ...state }, "");
  } catch {
    // History or storage may be restricted in a WebView. The links still work.
  }
}

export function rememberCatalogClick(product, page = window) {
  const from = page.location.href;
  updateHistory(page, { catalogPosition: { from, top: page.scrollY } });
  return { from, product, key: page.navigation?.currentEntry?.key, length: page.history.length, started: Date.now() };
}

export function catalogReturnPosition(page = window) {
  const position = page.history.state?.catalogPosition;
  if (position?.from !== page.location.href) return null;
  if (position.restoreOnReload) {
    updateHistory(page, { catalogPosition: { from: position.from, top: position.top } });
  } else if (navigationType(page) !== "back_forward") return null;
  return Number.isFinite(position.top) && position.top > 0 ? position.top : null;
}

export function restoreCatalogDocument(page = window) {
  let restoring = false;
  const restore = () => {
    if (restoring || page.location.pathname !== "/") return;
    restoring = true;
    // Reloading an in-place product can attach its new document to the earlier
    // catalog entry too. Back has the right URL but needs the actual catalog HTML.
    const position = page.history.state?.catalogPosition;
    if (position?.from === page.location.href) {
      updateHistory(page, { catalogPosition: { ...position, restoreOnReload: true } });
    }
    page.location.reload();
  };
  page.addEventListener("popstate", restore);
  page.addEventListener("pageshow", restore);
  restore();
}

export function recordProductDeparture(visit, page = window) {
  const departed = Date.now();
  if (!visit || visit.from !== page.location.href || departed - visit.started > VISIT_WINDOW) return;
  // A modified click or a link opened in a new tab doesn't leave this document.
  try {
    page.sessionStorage.setItem(VISIT_KEY, JSON.stringify({ ...visit, departed }));
  } catch {}
}

export function discardProductVisit(page = window) {
  try {
    page.sessionStorage.removeItem(VISIT_KEY);
  } catch {}
}

function takeProductVisit(page) {
  try {
    const visit = page.sessionStorage.getItem(VISIT_KEY);
    page.sessionStorage.removeItem(VISIT_KEY);
    return JSON.parse(visit);
  } catch {
    return null;
  }
}

function matchCatalogURL(fromHref, to) {
  let from;
  try {
    from = new URL(fromHref);
  } catch {
    return false;
  }
  if (to.origin !== from.origin || from.pathname !== to.pathname) return false;
  const filters = (url) => writeState(readState(url.searchParams)).toString();
  return filters(from) === filters(to);
}

function matchesCatalog(visit, link, page, fromHref = visit?.from) {
  if (!visit || visit.product !== page.location.href || page.history.length < 2) return false;
  const to = new URL(link.href);
  if (to.origin !== page.location.origin || !matchCatalogURL(fromHref, to)) return false;
  const current = page.navigation?.currentEntry;
  if (!current) return !visit.key;
  const previous = page.navigation.entries()[current.index - 1];
  // The entry key is available even when Referrer-Policy hides the previous URL.
  return previous && (visit.key ? previous.key === visit.key : previous.url === fromHref)
    && (!previous.url || matchCatalogURL(previous.url, to));
}

export function bindProductBack(link, page = window, catalogHref) {
  if (!link) return;
  const visit = takeProductVisit(page);
  const started = page.performance.timeOrigin;
  // Only the navigation that overlaps the catalog departure may claim the handoff.
  // Allow for browser precision reduction on both clocks.
  if (visit && navigationType(page) === "navigate" && started >= visit.started - 100 && started <= visit.departed + 100
      && page.history.length <= visit.length + 1 && matchesCatalog(visit, link, page)) {
    // Keep the proof on this entry for reloads and uncached Forward traversals.
    updateHistory(page, { catalogVisit: visit });
  }
  link.addEventListener("click", (event) => {
    if (!isPlainLinkClick(event, link)
        || !matchesCatalog(page.history.state?.catalogVisit, link, page, catalogHref?.())) return;
    page.history.back();
    event.preventDefault();
  });
}
