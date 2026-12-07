const SLOP = 6;
const THRESHOLD = 76;

const downward = (dx, dy) => dy > Math.abs(dx) * 1.2;

export function bindPullRefresh(indicator, { canStart, refresh }) {
  const doc = indicator.ownerDocument;
  const view = doc.defaultView;
  let enabled = false;
  let press, attempt, dismiss;

  function paint(state, offset = 0) {
    indicator.dataset.state = state;
    indicator.style.setProperty("--pull-offset", `${offset}px`);
    indicator.hidden = false;
  }

  function cancelPress() {
    if (!press) return;
    if (press.dragging) indicator.hidden = true;
    press = undefined;
    doc.removeEventListener("touchmove", move);
  }

  function reset() {
    cancelPress();
    attempt = undefined;
    clearTimeout(dismiss);
    indicator.hidden = true;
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
    return enabled && !attempt && !doc.hidden && view.scrollY <= .5
      && (view.visualViewport?.scale ?? 1) <= 1.01 && canStart();
  }

  async function update() {
    paint("loading");
    const ticket = attempt = {};
    let updated;
    try { updated = await refresh(); }
    catch { updated = false; }
    if (attempt !== ticket) return;
    attempt = undefined;
    if (updated === false) {
      paint("error");
      dismiss = setTimeout(() => { indicator.hidden = true; }, 3000);
    } else indicator.hidden = true;
  }

  function move(event) {
    if (!press || !eligible() || !event.cancelable || event.defaultPrevented || event.touches.length !== 1) {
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
    if (!down || dy < SLOP) indicator.hidden = true;
    else paint(dy >= THRESHOLD ? "ready" : "pull", Math.min(36, dy * .45 - 18));
  }

  doc.addEventListener("touchstart", (event) => {
    cancelPress();
    if (event.touches.length !== 1 || !eligible()
        || event.target.closest?.("input, select, textarea, button, label, [contenteditable]")) return;
    clearTimeout(dismiss);
    indicator.hidden = true;
    const { identifier, clientX, clientY } = event.touches[0];
    press = { id: identifier, x: clientX, y: clientY, dragging: false };
    // Only a touch that started at the top needs a non-passive move handler.
    doc.addEventListener("touchmove", move, { passive: false });
  }, { passive: true });

  doc.addEventListener("touchend", (event) => {
    if (!press) return;
    const touch = event.changedTouches[0];
    if (!touch) return cancelPress();
    const dy = touch.clientY - press.y;
    const ready = press.dragging && !event.defaultPrevented && event.touches.length === 0 && touch.identifier === press.id
      && dy >= THRESHOLD && downward(touch.clientX - press.x, dy) && eligible();
    if (press.dragging && event.cancelable) event.preventDefault();
    cancelPress();
    if (ready) void update();
  }, { passive: false });
  doc.addEventListener("touchcancel", cancelPress, { passive: true });
  doc.addEventListener("visibilitychange", () => { if (doc.hidden) cancelPress(); });

  return { reset, setEnabled };
}
