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
    };
  });

  let index = 0;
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
    image.alt = alt;
    image.src = url;
    return image;
  }

  function paint() {
    const view = dialog.open ? fullscreen : inline;
    const preview = photos[index].image;
    const full = dialog.open ? original : undefined;
    const ready = (image) => image?.complete && image.naturalWidth > 0;
    const shown = ready(full) ? full : ready(preview) ? preview : null;
    const selected = full ?? preview;
    const failed = selected?.complete && !selected.naturalWidth;
    if (view.frame.firstElementChild !== shown) {
      if (shown) view.frame.replaceChildren(shown);
      else view.frame.replaceChildren();
    }
    view.loading.hidden = Boolean(shown || failed);
    view.error.hidden = !failed;
    if (failed) {
      const copy = full ? "Фото в полном размере не загрузилось" : "Фото не загрузилось";
      const label = view.error.querySelector("p");
      if (label.textContent !== copy) label.textContent = copy;
    }
    const count = `${index + 1} / ${photos.length}`;
    if (view.count.textContent !== count) view.count.textContent = count;
  }

  function keepPreview(photo, image) {
    // Move the loaded image node rather than reassign a no-store URL on every swipe.
    photo.image = image;
    pending += 1;
    onSettled(image, () => {
      pending -= 1;
      if (photo === photos[index]) paint();
      preload();
    });
  }

  function preload() {
    while (pending < 3) {
      const selected = photos[index];
      const next = selected.image ? photos.find((photo) => !photo.image) : selected;
      if (!next) return;
      keepPreview(next, requestImage(next.preview, next.label, next === selected ? "high" : "low"));
    }
  }

  function forgetOriginal() {
    if (!original) return;
    original.onload = original.onerror = null;
    original.removeAttribute("src");
    original = undefined;
  }

  function select(retry = false) {
    const photo = photos[index];
    opener.href = photo.original;
    forgetOriginal();
    if (dialog.open) {
      const image = original = requestImage(photo.original, photo.label, "high");
      onSettled(image, () => {
        if (dialog.open && original === image) paint();
      });
    } else if (retry && photo.image?.complete && !photo.image.naturalWidth) {
      photo.image = null;
    }
    preload();
    paint();
  }

  function move(step) {
    if (!multiple) return;
    index = (index + step + photos.length) % photos.length;
    select();
  }

  function openFullscreen() {
    if (dialog.open) return;
    dialog.showModal();
    select();
  }

  keepPreview(photos[0], inline.frame.querySelector("img"));
  preload();
  paint();
  opener.setAttribute("aria-haspopup", "dialog");
  opener.setAttribute("aria-controls", dialog.id);
  opener.addEventListener("click", (event) => {
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    event.preventDefault();
    openFullscreen();
  });
  close.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    if (dialog.open) return;
    forgetOriginal();
    fullscreen.frame.replaceChildren();
    paint();
    opener.focus({ preventScroll: true });
  });

  for (const view of [inline, fullscreen]) {
    view.parent.querySelector("[data-prev]").addEventListener("click", () => move(-1));
    view.parent.querySelector("[data-next]").addEventListener("click", () => move(1));
    view.error.querySelector("[data-retry]").addEventListener("click", () => {
      (dialog.open ? close : opener).focus({ preventScroll: true });
      select(true);
    });
    if (multiple) {
      bindSwipe(view.stage, move);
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

function bindSwipe(stage, move) {
  let start;
  let swiped = false;
  stage.addEventListener("pointerdown", (event) => {
    swiped = false;
    start = event.isPrimary && event.pointerType !== "mouse"
      ? { id: event.pointerId, x: event.clientX, y: event.clientY } : null;
  });
  stage.addEventListener("pointercancel", () => { start = null; });
  stage.addEventListener("pointerup", (event) => {
    if (start?.id !== event.pointerId) return;
    const dx = event.clientX - start.x;
    const dy = event.clientY - start.y;
    start = null;
    if (Math.abs(dx) >= 40 && Math.abs(dx) > Math.abs(dy) * 1.25) {
      swiped = true;
      move(dx < 0 ? 1 : -1);
    }
  });
  stage.addEventListener("click", (event) => {
    if (swiped && event.detail > 0) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }, true);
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
