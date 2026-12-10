import { isPlainLinkClick } from "./catalog-history.mjs";

const LINK_HEADER = "X-Storefront-Telegram-Link";
const OPEN_TG_LINK = "web_app_open_tg_link";
const SELLER_TARGET = /^https:\/\/t\.me(\/[A-Za-z][A-Za-z0-9_]{3,31}\?text=[A-Za-z0-9%_.~-]+)$/;
const RESOLVE_BUDGET = 5000;

function nativeOpener(view) {
  const proxy = view.TelegramWebviewProxy;
  if (typeof proxy?.postEvent === "function") {
    return data => proxy.postEvent(OPEN_TG_LINK, JSON.stringify(data));
  }
  const external = view.external;
  if (typeof external?.notify === "function") {
    return eventData => external.notify(JSON.stringify({ eventType: OPEN_TG_LINK, eventData }));
  }
  return null;
}

export function bindSellerDraft(main, signal, view = window) {
  const seller = main?.querySelector('a[data-telegram-action="seller"][href]');
  if (!seller || signal?.aborted) return;
  const open = nativeOpener(view);
  if (!open) return;
  const { href: product, origin, pathname } = view.location;
  const action = `${origin}/api/v1${pathname.toLowerCase()}/telegram/seller`;
  if (!pathname.startsWith("/products/") || seller.href !== action) return;
  const isCurrent = () => main.isConnected && view.location.href === product && !signal?.aborted;
  let pending = false;

  // Handle on main so the click is counted by the action nav before we cancel it.
  main.addEventListener("click", async (event) => {
    if (!event.isTrusted || event.target.closest?.("a") !== seller
        || !isPlainLinkClick(event, seller) || !isCurrent()) return;
    event.preventDefault();
    if (pending) return;
    pending = true;

    const request = new AbortController();
    const cancel = () => request.abort();
    const timer = setTimeout(cancel, RESOLVE_BUDGET);
    signal?.addEventListener("abort", cancel, { once: true });
    try {
      const reply = await view.fetch(action, {
        mode: "same-origin", credentials: "omit", cache: "no-store",
        redirect: "error", referrerPolicy: "no-referrer", signal: request.signal,
        headers: { [LINK_HEADER]: "1" },
      });
      if (!isCurrent()) return;
      const target = reply.headers.get(LINK_HEADER) ?? "";
      const path = reply.status === 204 && target.length <= 1024 && SELLER_TARGET.exec(target)?.[1];
      if (!path) throw new Error("Telegram draft unavailable");
      // The native openTelegramLink event takes the complete path and query.
      open({ path_full: path });
    } catch {
      if (isCurrent()) view.location.assign(action);
    } finally {
      clearTimeout(timer);
      signal?.removeEventListener("abort", cancel);
      pending = false;
    }
  }, { signal });
}
