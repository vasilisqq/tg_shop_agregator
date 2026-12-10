const SLOP = 6;
const THRESHOLD = 76;
const TOP_TOLERANCE = 2; // Scroll offsets can round differently from the visible top edge.
const MAX_SHIFT = 58;
const LOADING_SHIFT = 44;
const MIN_LOADING_MS = 300;

const downward = (dx, dy) => dy > Math.abs(dx) * 1.2;

export function bindPullRefresh(surface, indicator, { canStart, refresh }) {
  const doc = surface.ownerDocument;
  const view = doc.defaultView;
  const { style } = surface;
  let enabled = false;
  let press, attempt, feedbackTimer;

  function paint(state, offset = 0) {
    style.setProperty("--catalog-pull-gap", `${Math.round(offset)}px`);
    style.setProperty("--catalog-pull-scale", String(Math.min(1, offset / LOADING_SHIFT)));
    indicator.dataset.state = state;
    indicator.hidden = false;
  }

  function hide() {
    indicator.hidden = true;
    style.removeProperty("--catalog-pull-gap");
    style.removeProperty("--catalog-pull-scale");
  }

  function cancelPress() {
    if (press?.dragging) hide();
    press = undefined;
  }

  function reset() {
    press = undefined;
    attempt = undefined;
    clearTimeout(feedbackTimer);
    hide();
  }

  function setEnabled(value) {
    if (enabled === value || (!view.navigator.maxTouchPoints && !("ontouchstart" in view))) return;
    enabled = value;
    if (!enabled) reset();
    doc.documentElement.classList.toggle("catalog-pull-enabled", enabled);
    // Use Telegram's native event without loading an external script. The native
    // header can still be swiped to minimize; only the WebView gesture changes.
    try {
      view.TelegramWebviewProxy?.postEvent("web_app_setup_swipe_behavior", JSON.stringify({ allow_vertical_swipe: !enabled }));
    } catch {
      // A missing or older bridge must not break the browser gesture handler.
    }
  }

  function eligible() {
    return enabled && !attempt && !doc.hidden && view.scrollY <= TOP_TOLERANCE
      && (view.visualViewport?.scale ?? 1) <= 1.01 && canStart();
  }

  async function update() {
    const ticket = attempt = {};
    const started = performance.now();
    paint("loading", LOADING_SHIFT);
    let updated;
    try { updated = await refresh(); }
    catch { updated = false; }
    if (attempt !== ticket) return;

    function settle() {
      if (attempt !== ticket) return;
      attempt = undefined;
      if (updated === false) {
        paint("error");
        feedbackTimer = setTimeout(hide, 3000);
      } else hide();
    }
    // The new cards are not delayed; just keep fast replies from making the icon flash.
    const remaining = MIN_LOADING_MS - (performance.now() - started);
    if (remaining > 0) feedbackTimer = setTimeout(settle, remaining);
    else settle();
  }

  // Install on the feed before the browser hit-tests the first touch. Adding a
  // blocking move listener after touchstart can be too late to intercept a pan.
  surface.addEventListener("touchmove", (event) => {
    if (!press) return;
    if (!eligible() || !event.cancelable || event.defaultPrevented || event.touches.length !== 1) {
      cancelPress();
      return;
    }
    const { identifier, clientX, clientY } = event.touches[0];
    if (identifier !== press.id) return cancelPress();
    const dx = clientX - press.x;
    const dy = clientY - press.y;
    const down = downward(dx, dy);
    if (!press.dragging) {
      if (Math.max(Math.abs(dx), Math.abs(dy)) < SLOP) return;
      if (!down) return cancelPress();
      press.dragging = true;
    }
    event.preventDefault();
    if (!down || dy < SLOP) hide();
    else paint(dy >= THRESHOLD ? "ready" : "pull", Math.min(MAX_SHIFT, (dy - SLOP) * .56));
  }, { passive: false });

  // Watch starts outside the feed too: a second finger cancels a pending pull.
  doc.addEventListener("touchstart", (event) => {
    cancelPress();
    if (event.touches.length !== 1 || !surface.contains(event.target) || !eligible()) return;
    clearTimeout(feedbackTimer);
    hide();
    const { identifier, clientX, clientY } = event.touches[0];
    press = { id: identifier, x: clientX, y: clientY, dragging: false };
  }, { capture: true, passive: true });

  surface.addEventListener("touchend", (event) => {
    if (!press) return;
    const touch = event.changedTouches[0];
    if (!touch) return cancelPress();
    const dy = touch.clientY - press.y;
    const ready = press.dragging && !event.defaultPrevented && event.touches.length === 0 && touch.identifier === press.id
      && dy >= THRESHOLD && downward(touch.clientX - press.x, dy) && eligible();
    if (press.dragging && event.cancelable) event.preventDefault();
    if (ready) {
      press = undefined;
      void update();
    } else cancelPress();
  }, { passive: false });
  surface.addEventListener("touchcancel", cancelPress, { passive: true });
  doc.addEventListener("visibilitychange", () => { if (doc.hidden) cancelPress(); });

  return { reset, setEnabled };
}
