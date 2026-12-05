export function loopedIndex(index, step, count) {
  return (index + step + count) % count;
}

export function swipeStep(distance, elapsed, width) {
  const travel = Math.abs(distance);
  const threshold = Math.max(40, Math.min(96, width * .22));
  const flick = travel >= 26 && elapsed > 0 && travel / elapsed >= .48;
  return travel >= threshold || flick ? (distance < 0 ? 1 : -1) : 0;
}

export function bindFilmstripScroll(region, strip, reducedMotion) {
  const view = strip.ownerDocument.defaultView;
  const clamp = (offset) => Math.max(0, Math.min(offset, strip.scrollWidth - strip.clientWidth));
  let frame = null;
  let target, position, velocity, written, lastTime;

  function stop() {
    if (frame !== null) view.cancelAnimationFrame(frame);
    frame = null;
  }

  function paint(time) {
    frame = null;
    // Don't fight a native scroll, e.g. when the browser brings a focused link into view.
    if (strip.scrollLeft !== written) return;
    target = clamp(target);
    const elapsed = Math.max(0, time - lastTime) / 54;
    lastTime = time;

    // A damped spring eases in and out; cap its velocity so a new target can't overshoot.
    const distance = target - position;
    if (velocity * distance < 0) velocity = 0;
    if (Math.abs(velocity) > Math.abs(distance)) velocity = distance;
    const decay = Math.exp(-elapsed);
    const drift = (velocity - distance) * elapsed;
    const remaining = (distance - drift) * decay;
    if (Math.abs(remaining) <= .4 || reducedMotion.matches) {
      strip.scrollLeft = target;
      return;
    }
    position = target - remaining;
    velocity = (velocity - drift) * decay;
    strip.scrollLeft = position;
    written = strip.scrollLeft;
    frame = view.requestAnimationFrame(paint);
  }

  function moveBy(delta) {
    if (!delta) return false;
    const at = strip.scrollLeft;
    if (frame !== null && written !== at) stop();
    // Add input to the destination, not to the intermediate position on screen.
    const next = clamp((frame === null ? at : target) + delta);
    if (frame === null && next === at) return false;
    target = next;
    if (reducedMotion.matches) {
      stop();
      strip.scrollLeft = target;
    } else if (frame === null) {
      position = written = at;
      velocity = 0;
      lastTime = view.performance.now();
      frame = view.requestAnimationFrame(paint);
    }
    return true;
  }

  strip.addEventListener("pointerdown", stop, { passive: true });
  region.addEventListener("wheel", (event) => {
    if (!event.cancelable || event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
    const { deltaMode, deltaX, deltaY } = event;
    const delta = Math.abs(deltaY) >= Math.abs(deltaX) ? deltaY : deltaX;
    const unit = deltaMode === 1 ? 16 : deltaMode === 2 ? strip.clientWidth : 1;
    if (moveBy(delta * unit)) event.preventDefault();
  }, { passive: false });
  return { moveBy, stop };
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
