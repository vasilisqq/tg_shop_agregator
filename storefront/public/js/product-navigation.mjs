import {
  bindProductBack, discardProductVisit, isPlainLinkClick, recordProductDeparture, rememberCatalogClick,
} from "./catalog-history.mjs";
import { openStartupBox } from "./product-startup.mjs";
import { bindProductStats } from "./storefront-stats.mjs";
import { bindSellerDraft } from "./telegram-actions.mjs";

const PRODUCT_PATH = /^\/products\/[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/i;
const PRODUCT_NAVIGATION_BUDGET = 7000;

async function loadPage(href, signal) {
  const request = new AbortController();
  const cancel = () => request.abort();
  const timer = setTimeout(cancel, PRODUCT_NAVIGATION_BUDGET);
  signal.addEventListener("abort", cancel, { once: true });
  try {
    const response = await fetch(href, {
      cache: "no-store", mode: "same-origin", redirect: "error", signal: request.signal,
      headers: { Accept: "text/html" },
    });
    if (![200, 404, 503].includes(response.status) || !response.headers.get("Content-Type")?.startsWith("text/html")) {
      throw new Error("Product page unavailable");
    }
    // A template is inert: do not run the standalone scripts or request the first
    // photo twice. Mount only the SSR product and its gallery controls.
    const template = document.createElement("template");
    template.innerHTML = await response.text();
    const { content } = template;
    const title = content.querySelector("title")?.textContent;
    const main = content.querySelector("main.product-page");
    const back = main?.querySelector("a.product-back[href]");
    const controls = content.querySelector("template#gallery-controls");
    const dialog = content.querySelector("dialog#photo-dialog");
    if (!title || !back || !controls || !dialog) throw new Error("Unexpected product page");
    return { title, main, back, controls, dialog, unavailable: response.status === 404 };
  } finally {
    clearTimeout(timer);
    signal.removeEventListener("abort", cancel);
  }
}

export function bindProductNavigation({ grid, view, startup, catalogHref, beforeProduct, onCatalog }) {
  const catalogTitle = document.title;
  const lid = startup.querySelector("[data-box-lid]");
  const closedLid = lid?.getAttribute("d");
  let active;
  let nativeVisit;

  async function showProduct(href, previous) {
    active?.controller.abort();
    const controller = new AbortController();
    const { signal } = controller;
    const visit = active = { href, previous, controller, unavailable: false };
    beforeProduct();
    view.replaceChildren();
    view.dataset.opened = "";
    startup.classList.remove("product-preview-startup");
    if (closedLid) lid.setAttribute("d", closedLid);
    startup.hidden = false;
    view.hidden = false;
    history.scrollRestoration = "manual";
    window.scrollTo(0, 0);
    openStartupBox(startup, signal);

    // The gallery is not part of catalog startup. Fetch it alongside the product.
    const gallery = import("./product-gallery.mjs?v=product-lead").catch(() => null);
    let page;
    try {
      page = await loadPage(href, signal);
    } catch {
      // Fall back to a normal document without adding a duplicate history entry.
      if (!signal.aborted && location.href === href) location.reload();
      return;
    }
    if (signal.aborted || location.href !== href) return;
    visit.unavailable = page.unavailable;
    const { title, main, back, controls, dialog } = page;
    document.title = title;
    view.replaceChildren(main, controls, dialog);
    const productShown = bindProductStats(main, signal);
    bindSellerDraft(main, signal);
    bindProductBack(back, window, catalogHref);
    const retry = main.querySelector('.empty-state a[href=""]');
    retry?.addEventListener("click", (event) => {
      if (!isPlainLinkClick(event, retry)) return;
      event.preventDefault();
      void showProduct(href, previous);
    });

    try {
      if (main.querySelector("#product-gallery")) {
        startup.classList.add("product-preview-startup");
        const module = await gallery;
        if (!signal.aborted && module) await module.startProduct(view, startup, signal);
      }
    } catch {
      // The standalone markup still has its photo link and all product details.
    } finally {
      if (!signal.aborted) {
        startup.hidden = true;
        productShown?.();
        if (document.activeElement === document.body) back.focus({ preventScroll: true });
      }
    }
  }

  function catalogPosition(focus = document.activeElement) {
    return { href: catalogHref(), top: window.scrollY, focus };
  }

  grid.addEventListener("click", (event) => {
    const link = event.target.closest("a.card-open[href]");
    if (!link || !isPlainLinkClick(event, link)) return;
    const url = new URL(link.href);
    if (url.origin !== location.origin || !PRODUCT_PATH.test(url.pathname)) return;
    const previous = catalogPosition(link);
    const visit = rememberCatalogClick(url.href);
    try {
      history.pushState({ catalogVisit: visit }, "", url);
    } catch {
      nativeVisit = visit;
      return;
    }
    event.preventDefault();
    void showProduct(url.href, previous);
  });

  window.addEventListener("pagehide", () => {
    recordProductDeparture(nativeVisit);
    nativeVisit = undefined;
  });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted && view.hidden) discardProductVisit();
  });

  window.addEventListener("popstate", () => {
    if (location.pathname === "/") {
      const { previous, unavailable = false } = active ?? {};
      active?.controller.abort();
      active = undefined;
      view.hidden = startup.hidden = true;
      view.replaceChildren();
      document.title = catalogTitle;
      onCatalog({ unavailable, position: previous?.href === location.href ? previous : null });
      if (previous?.href !== location.href) return;
      // This entry has its own saved browser scroll. Restore our live position
      // first, including if the buyer scrolled the catalog before hitting Forward.
      const restoration = history.scrollRestoration;
      history.scrollRestoration = "manual";
      window.scrollTo(0, previous.top);
      if (previous.focus?.isConnected) previous.focus.focus({ preventScroll: true });
      requestAnimationFrame(() => {
        if (view.hidden && location.href === previous.href) history.scrollRestoration = restoration;
      });
    } else if (history.state?.catalogVisit?.product === location.href && PRODUCT_PATH.test(location.pathname)) {
      if (active?.href !== location.href) void showProduct(location.href, active?.previous ?? catalogPosition());
    } else {
      location.reload();
    }
  });
}
