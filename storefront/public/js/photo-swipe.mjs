export function loopedIndex(index, step, count) {
  return (index + step + count) % count;
}

export function swipeStep(distance, elapsed, width) {
  const travel = Math.abs(distance);
  const threshold = Math.max(40, Math.min(96, width * .22));
  const flick = travel >= 26 && elapsed > 0 && travel / elapsed >= .48;
  return travel >= threshold || flick ? (distance < 0 ? 1 : -1) : 0;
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
    drag(dx);
  });
  stage.addEventListener("pointerup", (event) => {
    if (press?.id !== event.pointerId) return;
    const start = press;
    press = null;
    if (!start.dragging) return;
    const dx = event.clientX - start.x;
    drag(dx);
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

const shift = (distance) => `translate3d(${distance}px, 0, 0)`;

export function createSwipeTrack(frame, neighborAt, onFinish) {
  const center = frame.lastElementChild;
  const width = frame.getBoundingClientRect().width;
  const track = frame.ownerDocument.createElement("span");
  track.className = "photo-swipe-track";
  if (center) track.append(center);
  frame.append(track);

  let neighbor = null;
  let side = 0;
  let offset = 0;
  let step = 0;
  let motion;
  let finished = false;

  function resetNeighbor() {
    neighbor?.style.removeProperty("transform");
    neighbor?.removeAttribute("aria-hidden");
  }

  function refresh() {
    if (!side) return;
    const next = neighborAt(side);
    if (next !== neighbor) {
      resetNeighbor();
      neighbor?.remove();
      neighbor = next;
      if (neighbor) {
        neighbor.setAttribute("aria-hidden", "true");
        track.append(neighbor);
      }
    }
    // With two photos the same node can sit on either side, even mid-drag.
    if (neighbor) neighbor.style.transform = `translateX(${side * 100}%)`;
  }

  function finish() {
    if (finished) return;
    finished = true;
    if (motion) {
      motion.onfinish = null;
      motion.cancel();
    }
    resetNeighbor();
    const shown = step ? neighbor : center;
    frame.replaceChildren(...(shown ? [shown] : []));
    onFinish(step, shown);
  }

  return {
    refresh,
    finish,
    drag(distance) {
      offset = Math.max(-width, Math.min(width, distance));
      if (offset) side = offset < 0 ? 1 : -1;
      refresh();
      track.style.transform = shift(offset);
    },
    snap(selection, reducedMotion) {
      step = selection;
      const target = -step * width;
      if (reducedMotion || Math.abs(offset - target) < 1 || typeof track.animate !== "function") {
        finish();
        return;
      }
      motion = track.animate([{ transform: shift(offset) }, { transform: shift(target) }], {
        duration: 210, easing: "cubic-bezier(.2,.7,.22,1)", fill: "forwards",
      });
      motion.onfinish = finish;
    },
  };
}
