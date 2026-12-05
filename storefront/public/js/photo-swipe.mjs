export function loopedIndex(index, step, count) {
  return (index + step + count) % count;
}

export function swipeStep(distance, elapsed, width) {
  const travel = Math.abs(distance);
  const threshold = Math.max(40, Math.min(96, width * .22));
  const flick = travel >= 26 && elapsed > 0 && travel / elapsed >= .48;
  return travel >= threshold || flick ? (distance < 0 ? 1 : -1) : 0;
}

export function bindFilmstripWheel(region, strip) {
  region.addEventListener("wheel", (event) => {
    if (!event.cancelable || event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
    const { deltaMode, deltaX, deltaY } = event;
    const delta = Math.abs(deltaY) >= Math.abs(deltaX) ? deltaY : deltaX;
    if (!delta) return;
    const unit = deltaMode === 1 ? 16 : deltaMode === 2 ? strip.clientWidth : 1;
    const at = strip.scrollLeft;
    const target = Math.max(0, Math.min(at + delta * unit, strip.scrollWidth - strip.clientWidth));
    if (target === at) return;
    event.preventDefault();
    strip.scrollLeft = target;
  }, { passive: false });
}

export function bindPhotoWheel(region, move) {
  const threshold = 32;
  const pause = 160;
  let lastEvent = -Infinity;
  let direction = 0;
  let distance = 0;
  let moved = false;

  region.addEventListener("pointerleave", () => { lastEvent = -Infinity; });
  region.addEventListener("wheel", (event) => {
    if (!event.cancelable || event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
    const { deltaMode, deltaX, deltaY, timeStamp } = event;
    const delta = Math.abs(deltaY) >= Math.abs(deltaX) ? deltaY : deltaX;
    if (!delta) return;
    event.preventDefault();

    const step = Math.sign(delta);
    if (timeStamp - lastEvent >= pause || step !== direction) {
      direction = step;
      distance = 0;
      moved = false;
    }
    lastEvent = timeStamp;
    if (moved) return; // Don't count the trackpad's momentum as another gesture.
    distance += deltaMode ? threshold : Math.abs(delta);
    if (distance >= threshold) {
      moved = true;
      move(step);
    }
  }, { passive: false });
}

export function bindPhotoSwipe(stage, { start, drag, snap }) {
  let press;
  let swiped = false;

  function cancel() {
    if (press?.dragging) snap(0);
    press = null;
  }

  stage.addEventListener("pointerdown", (event) => {
    if (!event.isPrimary) {
      cancel(); // Let a second finger start a native pinch, not a slide.
      return;
    }
    swiped = false;
    press = event.pointerType !== "mouse"
      ? { id: event.pointerId, x: event.clientX, y: event.clientY, at: event.timeStamp, width: stage.clientWidth }
      : null;
  });
  stage.addEventListener("pointermove", (event) => {
    if (press?.id !== event.pointerId) return;
    const dx = event.clientX - press.x;
    const dy = event.clientY - press.y;
    if (!press.dragging) {
      if (Math.abs(dy) > 10 && Math.abs(dy) >= Math.abs(dx)) {
        press = null; // Leave vertical scrolling to the page.
        return;
      }
      if (Math.abs(dx) <= 10 || Math.abs(dx) <= 1.25 * Math.abs(dy)) return;
      if (!start()) { press = null; return; }
      press.dragging = swiped = true;
    }
    drag?.(dx);
  });
  stage.addEventListener("pointerup", (event) => {
    if (press?.id !== event.pointerId) return;
    const start = press;
    press = null;
    if (!start.dragging) return;
    const dx = event.clientX - start.x;
    drag?.(dx);
    snap(swipeStep(dx, event.timeStamp - start.at, start.width));
  });
  for (const name of ["pointercancel", "lostpointercapture"]) {
    stage.addEventListener(name, (event) => { if (press?.id === event.pointerId) cancel(); });
  }
  stage.addEventListener("click", (event) => {
    if (swiped && event.detail > 0) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }, true);
}
