function sendEvent(kind) {
  // Don't hold navigation for the request. Nothing about the buyer or current
  // URL is needed, even when a Telegram button immediately leaves the page.
  void fetch("/api/v1/events", {
    method: "POST", mode: "same-origin", keepalive: true, credentials: "omit",
    referrerPolicy: "no-referrer", redirect: "error", priority: "low",
    headers: { "X-Storefront-Event": kind },
  }).catch(() => {});
}

function visible() {
  return document.visibilityState === "visible" && !document.prerendering;
}

export function trackVisibleView(kind, isCurrent, signal) {
  if (signal?.aborted || !isCurrent()) return;
  if (visible()) {
    sendEvent(kind);
    return;
  }
  // A background tab or a prerendered document doesn't count until shown.
  function stop() {
    document.removeEventListener("visibilitychange", show);
    document.removeEventListener("prerenderingchange", show);
    signal?.removeEventListener("abort", stop);
  }
  function show() {
    if (!visible()) return;
    stop();
    if (isCurrent()) sendEvent(kind);
  }
  document.addEventListener("visibilitychange", show);
  document.addEventListener("prerenderingchange", show);
  signal?.addEventListener("abort", stop, { once: true });
}

export function bindProductStats(main, signal) {
  const path = location.pathname;
  if (!path.startsWith("/products/") || !main?.querySelector(".product-layout")) return;
  const isCurrent = () => main.isConnected && location.pathname === path && !signal?.aborted;

  function click(event) {
    if (!event.isTrusted || event.defaultPrevented || !isCurrent() || !visible()
        || event.button !== (event.type === "auxclick" ? 1 : 0)) return;
    const action = event.target.closest?.("a[data-telegram-action]")?.dataset.telegramAction;
    if (action === "seller") sendEvent("seller_click");
    if (action === "channel") sendEvent("channel_click");
  }
  const actions = main.querySelector(".product-actions");
  actions?.addEventListener("click", click);
  actions?.addEventListener("auxclick", click);
  return () => trackVisibleView("product_open", isCurrent, signal);
}
