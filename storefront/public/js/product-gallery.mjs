import { createOriginalLoader, waitUpTo } from "./loading.mjs";
import { bindFilmstripScroll, bindPhotoSwipe, bindPhotoWheel, loopedIndex } from "./photo-swipe.mjs";

const PREVIEW_STARTUP_BUDGET = 1200;
const PREVIEW_SLOTS = 3;
const PHOTO_TIMEOUT = 20_000;
const BOX_OPEN_DURATION = 540;
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");

export async function startProduct(view, startup, signal) {
  const gallery = view.querySelector("#product-gallery");
  let album;
  try {
    if (gallery) {
      album = bindGallery(view, gallery, signal);
      openStartupBox(startup, signal);
      await waitUpTo(album.lead, PREVIEW_STARTUP_BUDGET);
    }
  } finally {
    if (!signal?.aborted) startup.hidden = true;
  }
  if (!signal?.aborted) album?.viewer?.startPreload();
}

function openStartupBox(startup, signal) {
  const lid = startup.querySelector("[data-box-lid]");
  if (!lid || reducedMotion.matches) return;

  let start;
  function draw(now) {
    if (signal?.aborted || startup.hidden || reducedMotion.matches) return;
    start ??= now;
    const progress = Math.min((now - start) / BOX_OPEN_DURATION, 1);
    const angle = (48 - 138 * (1 - progress) ** 3) * Math.PI / 180;
    // Project the two moving corners around the fixed SVG hinge: (60, 68) to (211, 75).
    const x = -7 * Math.cos(angle) + 51 * Math.sin(angle);
    const y = -92 * Math.cos(angle) - 34 * Math.sin(angle);
    lid.setAttribute("d", `M${(60 + x).toFixed(2)} ${(68 + y).toFixed(2)} ${(211 + x).toFixed(2)} ${(75 + y).toFixed(2)} 211 75 60 68Z`);
    if (progress < 1) requestAnimationFrame(draw);
  }
  requestAnimationFrame(draw);
}

function bindGallery(view, gallery, signal) {
  const template = gallery.querySelector("template");
  const entries = [...template.content.querySelectorAll("[data-preview]")];
  const photos = entries.map((entry, i) => ({
    preview: entry.dataset.preview,
    original: `${entry.dataset.preview}?size=original`,
    label: `Фото ${i + 1} из ${entries.length}`,
  }));
  const controls = view.querySelector("#gallery-controls").content;
  const viewer = bindViewer(view.querySelector("#photo-dialog"), photos, controls, signal);
  const lead = bindFilmstrip(gallery.querySelector(".photo-carousel"), photos, controls, viewer, signal);
  return { lead, viewer };
}

function readyImage(image, url, signal) {
  return new Promise((resolve) => {
    let finished = false;
    const abort = () => finish(null);
    const timer = setTimeout(abort, PHOTO_TIMEOUT);
    function finish(ready) {
      if (finished) return;
      finished = true;
      clearTimeout(timer);
      signal?.removeEventListener("abort", abort);
      image.onload = image.onerror = null;
      if (!ready) image.removeAttribute("src");
      resolve(ready);
    }
    async function loaded() {
      if (image.naturalWidth) {
        try {
          await image.decode?.();
        } catch {
          // Some WebViews can still paint a loaded image when decode() rejects.
        }
      }
      finish(image.naturalWidth ? image : null);
    }
    if (signal?.aborted) return abort();
    signal?.addEventListener("abort", abort, { once: true });
    if (url === undefined && image.complete) void loaded();
    else {
      image.onload = loaded;
      image.onerror = () => finish(null);
      if (url !== undefined) image.src = url;
    }
  });
}

function requestImage(url, alt, priority, signal) {
  const image = new Image();
  image.decoding = "async";
  image.fetchPriority = priority;
  image.draggable = false;
  image.alt = alt;
  return readyImage(image, url, signal);
}

function drawPreview(image) {
  // Reuse decoded pixels without assigning the no-store URL again or moving the strip's node.
  const canvas = document.createElement("canvas");
  canvas.width = image.naturalWidth;
  canvas.height = image.naturalHeight;
  const context = canvas.getContext("2d");
  if (!context) return null;
  try {
    context.drawImage(image, 0, 0);
  } catch {
    return null;
  }
  canvas.setAttribute("role", "img");
  canvas.setAttribute("aria-label", image.alt);
  return canvas;
}

function bindArrowKeys(region, move) {
  region.addEventListener("keydown", (event) => {
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    const step = event.key === "ArrowLeft" ? -1 : event.key === "ArrowRight" ? 1 : 0;
    if (step && move(step) !== false) event.preventDefault();
  });
}

function bindFilmstrip(carousel, photos, controls, viewer, signal) {
  const strip = carousel.querySelector(".photo-strip");
  const track = strip.querySelector(".photo-strip-track");
  const first = track.querySelector("a");
  const scrolling = photos.length > 1 ? bindFilmstripScroll(carousel, strip, reducedMotion) : null;
  const lead = [];
  let requested = 1;
  let rendered = 0;
  let pending = 0;
  let updateArrows = () => {};

  if (scrolling) {
    strip.dataset.uniformHeight = "";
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
    const observer = typeof ResizeObserver === "function" ? new ResizeObserver(updateArrows) : null;
    observer?.observe(strip);
    signal?.addEventListener("abort", () => {
      observer?.disconnect();
      scrolling.stop();
    }, { once: true });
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
    if (index === 0 && image) return;
    const link = index === 0 ? first : document.createElement("a");
    if (image) {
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

  function watch(index, request) {
    pending += 1;
    const ready = request.then((preview) => {
      if (signal?.aborted) return;
      // Undefined is pending or not yet requested; null is a settled failure.
      photos[index].previewImage = preview;
      pending -= 1;
      // Add photos on the right only, so a late load cannot shift an existing seam.
      while (rendered < photos.length && photos[rendered].previewImage !== undefined) {
        render(rendered, photos[rendered].previewImage);
        rendered += 1;
      }
      updateArrows();
      viewer?.previewSettled(index);
      preload();
    });
    if (index < PREVIEW_SLOTS) lead.push(ready);
  }

  function preload() {
    while (pending < PREVIEW_SLOTS && requested < photos.length) {
      const index = requested++;
      const photo = photos[index];
      watch(index, requestImage(photo.preview, photo.label, index < PREVIEW_SLOTS ? "high" : "low", signal));
    }
  }

  prepareLink(first, 0);
  watch(0, readyImage(first.querySelector("img"), undefined, signal));
  preload();
  return Promise.all(lead);
}

function bindViewer(dialog, photos, controls, signal) {
  if (typeof dialog.showModal !== "function") return null;
  dialog.append(controls.cloneNode(true));
  const frame = dialog.querySelector(".photo-frame");
  const close = dialog.querySelector(".photo-close");
  const error = dialog.querySelector(".photo-error");
  const loading = dialog.querySelector(".photo-loading");
  const count = dialog.querySelector(".photo-count");
  const multiple = photos.length > 1;
  dialog.querySelector(".photo-controls").hidden = !multiple;

  let index = 0;
  let opener;
  let displayed = null;
  let finishSlide;
  let preloadEnabled = false;
  const pumpOriginals = createOriginalLoader(photos, {
    load: (photo, priority) => requestImage(photo.original, photo.label, priority, signal),
    state() {
      if (signal?.aborted) return { selected: null, preload: false };
      const connection = navigator.connection;
      return {
        selected: dialog.open ? photos[index] : null,
        preload: preloadEnabled && !document.hidden && !connection?.saveData
          && !["slow-2g", "2g"].includes(connection?.effectiveType),
      };
    },
    settled(photo) {
      if (photos[index] === photo) paint();
    },
  });

  function show(image, step) {
    finishSlide?.();
    if (!image) {
      frame.replaceChildren();
      return;
    }
    const previous = frame.lastElementChild;
    image.removeAttribute("aria-hidden");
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
    entering.onfinish = () => {
      finishSlide();
      paint();
    };
  }

  function paint(step = 0) {
    if (!dialog.open) return;
    const photo = photos[index];
    const source = photo.originalImage || photo.previewImage || null;
    // Let a preview finish sliding in before swapping it for a sharper original.
    if (source !== displayed && (step || !finishSlide)) {
      displayed = source;
      show(source && source === photo.previewImage ? drawPreview(source) : source, step);
    }
    const empty = !frame.lastElementChild;
    const failed = photo.originalImage === null && photo.previewImage !== undefined;
    loading.hidden = !empty || failed;
    error.hidden = !empty || !failed;
  }

  function select(step = 0) {
    count.textContent = photos[index].label;
    paint(step);
    pumpOriginals();
  }

  function clearFrame() {
    finishSlide?.();
    displayed = null;
    frame.replaceChildren();
  }

  function move(step) {
    if (!dialog.open) return;
    index = loopedIndex(index, step, photos.length);
    select(step);
  }

  close.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    if (dialog.open || signal?.aborted) return;
    clearFrame();
    opener.focus({ preventScroll: true });
  });
  signal?.addEventListener("abort", () => {
    if (dialog.open) dialog.close();
    clearFrame();
  }, { once: true });
  error.querySelector("[data-retry]").addEventListener("click", () => {
    if (!dialog.open || error.hidden) return;
    photos[index].originalImage = undefined;
    close.focus({ preventScroll: true });
    select();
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
    startPreload() {
      preloadEnabled = true;
      const connection = navigator.connection;
      document.addEventListener("visibilitychange", pumpOriginals);
      connection?.addEventListener?.("change", pumpOriginals);
      signal?.addEventListener("abort", () => {
        document.removeEventListener("visibilitychange", pumpOriginals);
        connection?.removeEventListener?.("change", pumpOriginals);
      }, { once: true });
      pumpOriginals();
    },
    previewSettled(photoIndex) {
      if (index === photoIndex) paint();
      pumpOriginals();
    },
    open(photoIndex, link) {
      if (dialog.open) return;
      clearFrame();
      index = photoIndex;
      opener = link;
      dialog.showModal();
      select();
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
