const REQUEST_TIMEOUT = 10_000;
const COVER_CONCURRENCY = 3;
const COVER_CACHE_SIZE = 24;
const ORIGINAL_CONCURRENCY = 2;

export async function json(url, signal) {
  const request = new AbortController();
  const abort = () => request.abort();
  signal?.addEventListener("abort", abort, { once: true });
  if (signal?.aborted) abort();
  const timer = setTimeout(abort, REQUEST_TIMEOUT);
  try {
    const response = await fetch(url, {
      signal: request.signal, headers: { Accept: "application/json" }, cache: "no-store",
    });
    if (!response.ok) throw new Error("Catalog unavailable");
    return await response.json();
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", abort);
  }
}

export async function waitUpTo(task, timeout) {
  let timer;
  try {
    await Promise.race([task, new Promise((resolve) => { timer = setTimeout(resolve, timeout); })]);
  } finally {
    clearTimeout(timer);
  }
}

function requestCover(url, signal, priority) {
  return new Promise((resolve) => {
    const image = new Image(320, 400);
    image.alt = "";
    image.decoding = "async";
    image.fetchPriority = priority;
    let settled = false;
    const finish = (ok) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      signal.removeEventListener("abort", cancel);
      image.onload = image.onerror = null;
      if (!ok) image.removeAttribute("src");
      resolve(ok ? image : null);
    };
    const cancel = () => finish(false);
    const timer = setTimeout(cancel, REQUEST_TIMEOUT);
    signal.addEventListener("abort", cancel, { once: true });
    image.onerror = cancel;
    image.onload = async () => {
      try {
        await image.decode?.();
      } catch {
        // Some WebViews reject decode() even though the loaded image can be displayed.
      }
      finish(image.naturalWidth > 0);
    };
    image.src = url;
  });
}

export function createCoverLoader(load = requestCover) {
  let active = 0;
  const queue = [];
  const recent = new Map();

  function remember(url, image) {
    recent.delete(url);
    recent.set(url, image);
    if (recent.size > COVER_CACHE_SIZE) recent.delete(recent.keys().next().value);
  }

  function pump() {
    while (queue.length && active < COVER_CONCURRENCY) {
      const { url, signal, priority, resolve } = queue.shift();
      if (signal.aborted) {
        resolve(null);
        continue;
      }
      const cached = recent.get(url);
      if (cached) {
        remember(url, cached);
        resolve(cached);
        continue;
      }
      active += 1;
      const done = (image) => {
        active -= 1;
        if (image && !signal.aborted) remember(url, image);
        resolve(signal.aborted ? null : image);
        pump();
      };
      void load(url, signal, priority).then(done, () => done(null));
    }
  }

  // Reuse a loaded node within this document, not an HTTP cache entry. A fresh
  // catalog response still decides whether to render the lot and its photo URL.
  return (url, signal, priority = "auto") => {
    if (signal.aborted) return Promise.resolve(null);
    const cached = recent.get(url);
    if (cached) {
      remember(url, cached);
      return Promise.resolve(cached);
    }
    return new Promise((resolve) => {
      queue.push({ url, signal, priority, resolve });
      pump();
    });
  };
}

export function createOriginalLoader(photos, { load, state, settled }) {
  const pending = new Set();
  const missed = new Set();
  const needsRequest = (photo) => photo.originalImage === undefined && !pending.has(photo);

  function request(photo, background) {
    pending.add(photo);
    const done = (image) => {
      pending.delete(photo);
      // A failed warmup can be retried on demand, but never in the background loop.
      if (background && !image) missed.add(photo);
      else photo.originalImage = image;
      settled(photo);
      pump();
    };
    void load(photo, background ? "low" : "high").then(done, () => done(null));
  }

  function pump() {
    const { selected, preload } = state();
    if (selected && pending.size < ORIGINAL_CONCURRENCY && needsRequest(selected)) {
      request(selected, false);
    }
    // Warm one original at a time and leave the other slot for the viewer.
    if (!preload || pending.size) return;
    const next = photos.find((photo) => photo.previewImage && needsRequest(photo) && !missed.has(photo));
    if (next) request(next, true);
  }

  return pump;
}
