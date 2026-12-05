import { bindPhotoSwipe, bindPhotoWheel, createSwipeTrack, loopedIndex } from "./photo-swipe.mjs";

const gallery = document.querySelector("#product-gallery");
if (gallery) bindGallery(gallery);

function bindGallery(gallery) {
  const template = gallery.querySelector("template");
  const entries = [...template.content.querySelectorAll("[data-preview]")];
  const photos = entries.map((entry, i) => ({
    preview: entry.dataset.preview,
    original: `${entry.dataset.preview}?size=original`,
    label: `Фото ${i + 1} из ${entries.length}`,
    image: null,
  }));
  const carousel = gallery.querySelector(".photo-carousel");
  const dialog = document.querySelector("#photo-dialog");
  const close = dialog.querySelector(".photo-close");
  const opener = carousel.querySelector(".product-media");
  const controls = document.querySelector("#gallery-controls");
  const multiple = photos.length > 1;
  const [inline, fullscreen] = [carousel, dialog].map((parent) => {
    parent.append(controls.content.cloneNode(true));
    parent.querySelector(".photo-controls").hidden = !multiple;
    return {
      parent,
      stage: parent.querySelector("[data-swipe]"),
      frame: parent.querySelector(".photo-frame"),
      error: parent.querySelector(".photo-error"),
      loading: parent.querySelector(".photo-loading"),
      count: parent.querySelector(".photo-count"),
      index: null,
      finishSlide: null,
      swipe: null,
    };
  });

  const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
  let active = inline;
  let index = 0;
  let direction = 0;
  let pending = 0;
  let original;

  function onSettled(image, done) {
    if (image.complete) {
      queueMicrotask(done);
      return;
    }
    image.onload = image.onerror = () => {
      image.onload = image.onerror = null;
      done();
    };
  }

  function requestImage(url, alt, priority) {
    const image = new Image();
    image.decoding = "async";
    image.fetchPriority = priority;
    image.draggable = false;
    image.alt = alt;
    image.src = url;
    return image;
  }

  const ready = (image) => image?.complete && image.naturalWidth > 0;

  function showImage(view, image) {
    const previous = view.frame.lastElementChild;
    if (previous === image) return;
    view.finishSlide?.();
    const slide = direction && view.index !== index && ready(previous) && image
      && !reducedMotion.matches && typeof image.animate === "function";
    view.index = image ? index : null;
    if (!slide) {
      view.frame.replaceChildren(...(image ? [image] : []));
      return;
    }

    const shift = 100 * direction;
    const still = { transform: "translateX(0)" };
    const timing = { duration: 240, easing: "cubic-bezier(.22,.7,.22,1)", fill: "both" };
    previous.setAttribute("aria-hidden", "true");
    view.frame.append(image);
    const leaving = previous.animate([still, { transform: `translateX(${-shift}%)` }], timing);
    const entering = image.animate([{ transform: `translateX(${shift}%)` }, still], timing);
    view.finishSlide = () => {
      entering.onfinish = null;
      entering.cancel();
      leaving.cancel();
      previous.remove();
      previous.removeAttribute("aria-hidden");
      view.finishSlide = null;
    };
    entering.onfinish = () => {
      view.finishSlide();
      if (view === active) paint();
    };
  }

  function paint() {
    const view = active;
    if (view.swipe) {
      view.swipe.track.refresh();
      return;
    }
    const preview = photos[index].image;
    const full = view === fullscreen ? original : undefined;
    const shown = ready(full) ? full : ready(preview) ? preview : null;
    const selected = full ?? preview;
    const failed = selected?.complete && !selected.naturalWidth;
    if (shown) {
      // Upgrade the same slide to its original after it has finished moving.
      if (!view.finishSlide || view.index !== index) showImage(view, shown);
    } else if (failed) {
      showImage(view, null);
    }
    // While the next photo loads, leave the current one visible and tappable.
    const shownIndex = view.frame.lastElementChild ? view.index ?? index : index;
    if (view === inline) opener.setAttribute("href", photos[shownIndex].original);
    view.loading.hidden = Boolean(shown || failed);
    view.error.hidden = !failed;
    if (failed) {
      const copy = full ? "Фото в полном размере не загрузилось" : "Фото не загрузилось";
      const label = view.error.querySelector("p");
      if (label.textContent !== copy) label.textContent = copy;
    }
    const count = photos[shownIndex].label;
    if (view.count.textContent !== count) view.count.textContent = count;
  }

  function keepPreview(photo, image) {
    // Move the loaded image node rather than reassign a no-store URL on every swipe.
    photo.image = image;
    pending += 1;
    onSettled(image, () => {
      pending -= 1;
      if (active.swipe || photo === photos[index]) paint();
      preload();
    });
  }

  function preload() {
    const nearby = [index, loopedIndex(index, 1, photos.length), loopedIndex(index, -1, photos.length)];
    while (pending < 3) {
      const next = nearby.map((i) => photos[i]).find((photo) => !photo.image)
        ?? photos.find((photo) => !photo.image);
      if (!next) return;
      keepPreview(next, requestImage(next.preview, next.label, next === photos[index] ? "high" : "low"));
    }
  }

  function forgetOriginal() {
    if (!original) return;
    original.onload = original.onerror = null;
    // Cancel an in-flight request, but let a displayed original slide out.
    if (!original.isConnected) original.removeAttribute("src");
    original = undefined;
  }

  function select(retry = false) {
    const photo = photos[index];
    forgetOriginal();
    if (active === fullscreen) {
      const image = original = requestImage(photo.original, photo.label, "high");
      onSettled(image, () => {
        if (active === fullscreen && original === image) paint();
      });
    } else if (retry && photo.image?.complete && !photo.image.naturalWidth) {
      photo.image = null;
    }
    preload();
    paint();
  }

  function move(step) {
    if (!multiple) return;
    active.swipe?.track.finish();
    index = loopedIndex(index, step, photos.length);
    direction = step;
    select();
  }

  function startSwipe(view) {
    if (view !== active) return false;
    view.swipe?.track.finish();
    view.finishSlide?.();
    const from = view.frame.lastElementChild ? view.index ?? index : index;
    const track = createSwipeTrack(view.frame, (step) => {
      const number = loopedIndex(from, step, photos.length);
      const preview = photos[number].image;
      if (ready(preview)) return preview;
      return view === fullscreen && number === index && ready(original) ? original : null;
    }, (step, image) => {
      view.swipe = null;
      if (step) view.index = image ? loopedIndex(from, step, photos.length) : null;
      if (view === active) paint();
    });
    view.swipe = { from, track };
    view.error.hidden = view.loading.hidden = true;
    return true;
  }

  function snapSwipe(view, step) {
    if (!view.swipe) return;
    const { from, track } = view.swipe;
    if (step) {
      index = loopedIndex(from, step, photos.length);
      direction = 0;
      select(); // Only a committed swipe requests an original in the viewer.
    }
    track.snap(step, reducedMotion.matches);
  }

  function openFullscreen() {
    if (active === fullscreen) return;
    inline.swipe?.track.finish();
    inline.finishSlide?.();
    if (inline.frame.lastElementChild) index = inline.index ?? index;
    direction = 0;
    dialog.showModal();
    active = fullscreen;
    select();
  }

  inline.index = 0;
  keepPreview(photos[0], inline.frame.querySelector("img"));
  preload();
  paint();
  if (typeof dialog.showModal === "function") {
    opener.setAttribute("aria-haspopup", "dialog");
    opener.setAttribute("aria-controls", dialog.id);
    opener.addEventListener("click", (event) => {
      if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      event.preventDefault();
      openFullscreen();
    });
  }
  close.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    active = inline;
    fullscreen.swipe?.track.finish();
    fullscreen.finishSlide?.();
    fullscreen.frame.replaceChildren();
    fullscreen.index = null;
    forgetOriginal();
    direction = 0;
    paint();
    opener.focus({ preventScroll: true });
  });

  for (const view of [inline, fullscreen]) {
    view.parent.querySelector("[data-prev]").addEventListener("click", () => move(-1));
    view.parent.querySelector("[data-next]").addEventListener("click", () => move(1));
    view.error.querySelector("[data-retry]").addEventListener("click", () => {
      (active === fullscreen ? close : opener).focus({ preventScroll: true });
      select(true);
    });
    if (multiple) {
      bindPhotoWheel(view.parent, move);
      bindPhotoSwipe(view.stage, {
        start: () => startSwipe(view),
        drag: (distance) => view.swipe?.track.drag(distance),
        snap: (step) => snapSwipe(view, step),
      });
      bindTouchTaps(view.parent);
    }
    view.parent.addEventListener("keydown", (event) => {
      if (!multiple || event.altKey || event.ctrlKey || event.metaKey) return;
      if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
        event.preventDefault();
        move(event.key === "ArrowLeft" ? -1 : 1);
      }
    });
  }
}

function bindTouchTaps(container) {
  // Chromium can suppress the click from a quick tap after a swipe, even on another control.
  // Activate only a short, stationary finger press; leave scrolling, zoom and long-press native.
  let tap;
  const staysPut = (touch, start) => touch.identifier === start.id
    && Math.hypot(touch.clientX - start.x, touch.clientY - start.y) <= 10;

  container.addEventListener("touchstart", (event) => {
    const control = event.target.closest("a.product-media, button");
    const touch = event.touches[0];
    tap = control && event.touches.length === 1
      ? { control, id: touch.identifier, x: touch.clientX, y: touch.clientY, at: event.timeStamp }
      : null;
  }, { passive: true });
  container.addEventListener("touchmove", (event) => {
    if (tap && (event.touches.length !== 1 || !staysPut(event.touches[0], tap))) tap = null;
  }, { passive: true });
  container.addEventListener("touchcancel", () => { tap = null; }, { passive: true });
  container.addEventListener("touchend", (event) => {
    const start = tap;
    tap = null;
    if (!start || !event.cancelable || event.touches.length || event.changedTouches.length !== 1
      || !staysPut(event.changedTouches[0], start) || event.timeStamp - start.at >= 450) return;
    event.preventDefault();
    start.control.click();
  }, { passive: false });
}
