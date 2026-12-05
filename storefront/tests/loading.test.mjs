import assert from "node:assert/strict";
import { test } from "node:test";
import { createCoverLoader, createOriginalLoader, json, waitUpTo } from "../public/js/loading.mjs";

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

test("only three covers load at once, and a loaded node is reused without waiting in the queue", async () => {
  const requests = [];
  const load = createCoverLoader((url, signal, priority) => {
    const job = deferred();
    requests.push({ url, signal, priority, ...job });
    return job.promise;
  });
  const { signal } = new AbortController();
  const [first, ...rest] = ["a", "b", "c", "d"].map((url) => load(url, signal, "low"));
  assert.deepEqual(requests.map(({ url }) => url), ["a", "b", "c"]);
  assert.equal(requests[0].priority, "low");
  const node = { id: "a" };
  requests[0].resolve(node);
  assert.equal(await first, node);
  assert.deepEqual(requests.map(({ url }) => url), ["a", "b", "c", "d"]);
  assert.equal(await load("a", signal), node);
  assert.equal(requests.length, 4);
  for (const request of requests.slice(1)) request.resolve({ id: request.url });
  assert.deepEqual(await Promise.all(rest), [{ id: "b" }, { id: "c" }, { id: "d" }]);
});

test("changing a query discards queued covers and does not retain failed loads", async () => {
  const previous = new AbortController();
  const { signal } = new AbortController();
  const urls = [];
  const load = createCoverLoader((url, signal) => {
    urls.push(url);
    return signal === previous.signal
      ? new Promise((resolve) => signal.addEventListener("abort", () => resolve(null), { once: true }))
      : Promise.resolve(urls.length === 4 ? null : { id: url });
  });
  const old = ["a", "b", "c", "discard"].map((url) => load(url, previous.signal));
  const fresh = load("new", signal);
  previous.abort();
  assert.deepEqual(await Promise.all(old), [null, null, null, null]);
  assert.equal(await fresh, null);
  assert.deepEqual(await load("new", signal), { id: "new" });
  assert.deepEqual(urls, ["a", "b", "c", "new", "new"]);
});

test("the recent cover cache evicts old nodes", async () => {
  let fetches = 0;
  const load = createCoverLoader(async (url) => ({ url, request: ++fetches }));
  const { signal } = new AbortController();
  const first = await load("0", signal);
  for (let i = 1; i < 25; i++) await load(String(i), signal);
  assert.equal((await load("24", signal)).request, 25);
  assert.notEqual(await load("0", signal), first);
  assert.equal(fetches, 26);
});

function photoRequests() {
  const photos = Array.from("abcd", (id) => ({ id }));
  const state = { preload: false, selected: null };
  const jobs = [];
  const pump = createOriginalLoader(photos, {
    state: () => state,
    load(photo, priority) {
      const job = deferred();
      jobs.push(job);
      requests.push([photo.id, priority]);
      return job.promise;
    },
    settled() {},
  });
  const requests = [];
  async function finish(index, image) {
    jobs[index].resolve(image);
    await jobs[index].promise;
  }
  return { photos, state, requests, pump, finish };
}

test("originals warm one at a time after their previews and are reused by the viewer", async () => {
  const { photos: [a, b, c], state, requests, pump, finish } = photoRequests();
  a.previewImage = {};
  c.previewImage = {};
  pump();
  assert.deepEqual(requests, []);
  state.preload = true;
  pump();
  assert.deepEqual(requests, [["a", "low"]]);
  state.selected = a;
  pump();
  assert.equal(requests.length, 1);
  state.selected = null;
  const original = {};
  await finish(0, original);
  assert.equal(a.originalImage, original);
  assert.deepEqual(requests, [["a", "low"], ["c", "low"]]);
  b.previewImage = {};
  state.preload = false;
  await finish(1, {});
  state.selected = a;
  pump();
  assert.equal(requests.length, 2);
  state.preload = true;
  pump();
  assert.deepEqual(requests.at(-1), ["b", "low"]);
  await finish(2, {});
});

test("the selected original takes a free slot and supersedes a selection that had to wait", async () => {
  const { photos, state, requests, pump, finish } = photoRequests();
  for (const photo of photos) photo.previewImage = {};
  state.preload = true;
  pump();
  for (const index of [2, 1, 3]) {
    state.selected = photos[index];
    pump();
  }
  assert.deepEqual(requests, [["a", "low"], ["c", "high"]]);
  await finish(0, {});
  assert.deepEqual(requests.at(-1), ["d", "high"]);
  state.selected = null;
  await finish(1, {});
  assert.equal(requests.length, 3);
  await finish(2, {});
  assert.deepEqual(requests.at(-1), ["b", "low"]);
  await finish(3, {});
});

test("a failed background original is skipped until the viewer asks for it", async () => {
  const { photos: [a, b], state, requests, pump, finish } = photoRequests();
  a.previewImage = {};
  b.previewImage = {};
  state.preload = true;
  pump();
  await finish(0, null);
  await finish(1, {});
  assert.deepEqual(requests, [["a", "low"], ["b", "low"]]);
  assert.equal(a.originalImage, undefined);
  state.selected = a;
  pump();
  assert.deepEqual(requests.at(-1), ["a", "high"]);
  await finish(2, null);
  assert.equal(a.originalImage, null);
  assert.equal(requests.length, 3);
});

test("a slow cover stops blocking startup without cancelling the image", async () => {
  const cover = deferred();
  let loaded = false;
  const settled = cover.promise.then(() => { loaded = true; });
  await waitUpTo(settled, 1);
  assert.equal(loaded, false);
  cover.resolve();
  await settled;
  assert.equal(loaded, true);
});

test("the API request gets cancelled with the listing that started it", async ({ mock }) => {
  const parent = new AbortController();
  mock.method(globalThis, "fetch", (_url, { signal, cache }) => {
    assert.equal(cache, "no-store");
    return new Promise((_resolve, reject) => {
      signal.addEventListener("abort", () => reject(signal.reason), { once: true });
    });
  });
  const work = json("/api/v1/products", parent.signal);
  parent.abort();
  await assert.rejects(work, { name: "AbortError" });
});
