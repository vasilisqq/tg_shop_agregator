import { waitUpTo } from "./loading.mjs";
import { bindFilmstripScroll, bindPhotoSwipe, bindPhotoWheel, loopedIndex } from "./photo-swipe.mjs";

const PREVIEW_STARTUP_BUDGET = 1200;
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
const gallery = document.querySelector("#product-gallery");
if (gallery) void startProduct(gallery);

async function startProduct(gallery) {
  const startup = document.getElementById("product-startup");
  try {
    const lead = bindGallery(gallery).then(async (image) => {
      if (!image.naturalWidth) return;
      try {
        await image.decode?.();
      } catch {
        // A WebView may still paint a loaded image even when decode() rejects.
      }
    });
    await waitUpTo(lead, PREVIEW_STARTUP_BUDGET);
  } finally {
    startup.hidden = true;
  }
}

function bindGallery(gallery) {
  const template = gallery.querySelector("template");
  const entries = [...template.content.querySelectorAll("[data-preview]")];
  const photos = entries.map((entry, i) => ({
    preview: entry.dataset.preview,
    original: `${entry.dataset.preview}?size=original`,
    label: `Фото ${i + 1} из ${entries.length}`,
  }));
  const controls = document.querySelector("#gallery-controls").content;
  return bindFilmstrip(gallery.querySelector(".photo-carousel"), photos, controls, bindViewer(photos, controls));
}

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

function bindArrowKeys(region, move) {
  region.addEventListener("keydown", (event) => {
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    const step = event.key === "ArrowLeft" ? -1 : event.key === "ArrowRight" ? 1 : 0;
    if (step && move(step) !== false) event.preventDefault();
  });
}

function bindFilmstrip(carousel, photos, controls, viewer) {
  const strip = carousel.querySelector(".photo-strip");
  const track = strip.querySelector(".photo-strip-track");
  const first = track.querySelector("a");
  const scrolling = photos.length > 1 ? bindFilmstripScroll(carousel, strip, reducedMotion) : null;
  const settled = [];
  let requested = 1;
  let rendered = 0;
  let pending = 0;
  let updateArrows = () => {};

  if (scrolling) {
    const nav = carousel.appendChild(controls.querySelector(".photo-controls").cloneNode(true));
    const previous = nav.querySelector("[data-prev]");
    const next = nav.querySelector("[data-next]");
    nav.querySelector(".photo-count").remove();
    const move = (step) => scrolling.moveBy(step * strip.clientWidth * .7);

    function disable(button, disabled) {
      const value = String(disabled);
      if (button.getAttribute("aria-disabled") !== value) button.setAttribute("aria-disabled", value);
    }

    updateArrows = () => {
      const limit = strip.scrollWidth - strip.clientWidth;
      const at = strip.scrollLeft;
      const hidden = limit <= 0;
      if (nav.hidden !== hidden) nav.hidden = hidden;
      disable(previous, at <= 0);
      disable(next, at >= limit);
    };

    previous.addEventListener("click", () => move(-1));
    next.addEventListener("click", () => move(1));
    bindArrowKeys(carousel, move);
    strip.addEventListener("scroll", updateArrows, { passive: true });
    if (typeof ResizeObserver === "function") new ResizeObserver(updateArrows).observe(strip);
    updateArrows();
  }

  function prepareLink(link, index) {
    if (!viewer) return;
    link.setAttribute("aria-haspopup", "dialog");
    link.setAttribute("aria-controls", viewer.id);
    link.addEventListener("click", (event) => {
      if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      event.preventDefault();
      scrolling?.stop();
      viewer.open(index, link);
    });
  }

  function render(index, image) {
    if (index === 0 && image.naturalWidth) return;
    const link = index === 0 ? first : document.createElement("a");
    if (image.naturalWidth) {
      link.append(image);
    } else {
      const note = document.createElement("span");
      note.className = "photo-strip-unavailable";
      note.textContent = "Фото не загрузилось";
      link.replaceChildren(note);
    }
    if (index === 0) return;
    link.className = "photo-strip-item";
    link.href = photos[index].original;
    link.setAttribute("aria-label", `Открыть ${photos[index].label.toLowerCase()} на весь экран`);
    prepareLink(link, index);
    track.append(link);
  }

  function watch(index, image, onReady) {
    pending += 1;
    onSettled(image, () => {
      settled[index] = image;
      pending -= 1;
      // Add photos on the right only, so a late load cannot shift an existing seam.
      while (settled[rendered]) {
        render(rendered, settled[rendered]);
        rendered += 1;
      }
      onReady?.(image);
      updateArrows();
      preload();
    });
  }

  function preload() {
    while (pending < 3 && requested < photos.length) {
      const index = requested++;
      const photo = photos[index];
      watch(index, requestImage(photo.preview, photo.label, "low"));
    }
  }

  prepareLink(first, 0);
  return new Promise((resolve) => {
    watch(0, first.querySelector("img"), resolve);
    preload();
  });
}

function bindViewer(photos, controls) {
  const dialog = document.querySelector("#photo-dialog");
  if (typeof dialog.showModal !== "function") return null;
  dialog.append(controls.cloneNode(true));
  const frame = dialog.querySelector(".photo-frame");
  const close = dialog.querySelector(".photo-close");
  const error = dialog.querySelector(".photo-error");
  const loading = dialog.querySelector(".photo-loading");
  const count = dialog.querySelector(".photo-count");
  const multiple = photos.length > 1;
  dialog.querySelector(".photo-controls").hidden = !multiple;
  error.querySelector("p").textContent = "Фото в полном размере не загрузилось";

  let index = 0;
  let opener;
  let original;
  let finishSlide;

  function show(image, step) {
    const previous = frame.lastElementChild;
    finishSlide?.();
    if (!step || !previous || reducedMotion.matches || typeof image.animate !== "function") {
      frame.replaceChildren(image);
      return;
    }
    const shift = 100 * step;
    const still = { transform: "translateX(0)" };
    const timing = { duration: 240, easing: "cubic-bezier(.22,.7,.22,1)", fill: "both" };
    previous.setAttribute("aria-hidden", "true");
    frame.append(image);
    const leaving = previous.animate([still, { transform: `translateX(${-shift}%)` }], timing);
    const entering = image.animate([{ transform: `translateX(${shift}%)` }, still], timing);
    finishSlide = () => {
      entering.onfinish = null;
      entering.cancel();
      leaving.cancel();
      previous.remove();
      finishSlide = null;
    };
    entering.onfinish = finishSlide;
  }

  function cancelOriginal() {
    if (!original) return;
    original.onload = original.onerror = null;
    original.removeAttribute("src");
    original = undefined;
  }

  function load(step = 0) {
    const photo = photos[index];
    cancelOriginal();
    loading.hidden = false;
    error.hidden = true;
    const image = original = requestImage(photo.original, photo.label, "high");
    onSettled(image, () => {
      if (!dialog.open || image !== original) return;
      original = undefined;
      loading.hidden = true;
      if (image.naturalWidth) {
        show(image, step);
        count.textContent = photo.label;
      } else {
        error.hidden = false;
      }
    });
  }

  function move(step) {
    if (!dialog.open) return;
    index = loopedIndex(index, step, photos.length);
    load(step);
  }

  close.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    if (dialog.open) return;
    cancelOriginal();
    finishSlide?.();
    frame.replaceChildren();
    opener.focus({ preventScroll: true });
  });
  error.querySelector("[data-retry]").addEventListener("click", () => {
    close.focus({ preventScroll: true });
    load();
  });
  if (multiple) {
    dialog.querySelector("[data-prev]").addEventListener("click", () => move(-1));
    dialog.querySelector("[data-next]").addEventListener("click", () => move(1));
    bindArrowKeys(dialog, move);
    bindPhotoWheel(dialog, move);
    bindPhotoSwipe(dialog.querySelector("[data-swipe]"), {
      start: () => dialog.open,
      snap: (step) => { if (step) move(step); },
    });
    bindTouchTaps(dialog);
  }

  return {
    id: dialog.id,
    open(photoIndex, link) {
      if (dialog.open) return;
      finishSlide?.();
      frame.replaceChildren();
      count.textContent = "";
      index = photoIndex;
      opener = link;
      dialog.showModal();
      load();
    },
  };
}

function bindTouchTaps(container) {
  // Chromium can suppress the click from a quick tap after a swipe, even on another control.
  // Activate only a short, stationary finger press; leave scrolling, zoom and long-press native.
  let tap;
  const staysPut = (touch, start) => touch.identifier === start.id
    && Math.hypot(touch.clientX - start.x, touch.clientY - start.y) <= 10;

  container.addEventListener("touchstart", (event) => {
    const control = event.target.closest("button");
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
