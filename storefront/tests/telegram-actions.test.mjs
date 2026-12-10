import assert from "node:assert/strict";
import { test } from "node:test";
import { bindSellerDraft } from "../public/js/telegram-actions.mjs";

const origin = "https://store.test";
const path = "/products/32dc54e6-afef-5abb-841f-7751b0780fa7";
const action = `${origin}/api/v1${path}/telegram/seller`;
const header = "X-Storefront-Telegram-Link";
const draft = "Здравствуйте! Объявление ещё актуально?\nhttps://t.me/test_shop/17";
const target = `https://t.me/seller_demo?text=${encodeURIComponent(draft).replace("!", "%21")}`;
const reply = (status = 204, url = target) => new Response(null, { status, headers: { [header]: url } });

function fixture({ bridge = "native", fetch = reply, signal } = {}) {
  const calls = { requests: [], opened: [], navigations: [] };
  const location = new URL(`${path}?size=M`, origin);
  location.assign = href => calls.navigations.push(href);
  const view = { location, fetch: (href, options) => {
    calls.requests.push({ href, options });
    return fetch();
  } };
  if (bridge === "native") view.TelegramWebviewProxy = {
    postEvent: (eventType, data) => calls.opened.push({ eventType, eventData: JSON.parse(data) }),
  };
  if (bridge === "desktop") view.external = {
    notify: data => calls.opened.push(JSON.parse(data)),
  };
  if (bridge === "broken") view.TelegramWebviewProxy = {
    postEvent: () => { throw new Error("bridge unavailable"); },
  };

  let listener;
  const seller = { href: action };
  const main = {
    isConnected: true, querySelector: () => seller,
    addEventListener: (_event, handle) => { listener = handle; },
  };
  bindSellerDraft(main, signal, view);
  function click(options = {}, link = seller) {
    const event = {
      isTrusted: true, button: 0, defaultPrevented: false,
      target: { closest: () => link },
      preventDefault() { this.defaultPrevented = true; },
      ...options,
    };
    return { event, finished: listener?.(event) };
  }
  return { click, calls };
}

for (const bridge of ["native", "desktop"]) {
  test(`${bridge} Mini App passes the full seller draft to Telegram after the click`, async () => {
    const { click, calls } = fixture({ bridge });
    assert.equal(calls.requests.length, 0);
    const { event, finished } = click();
    assert.equal(event.defaultPrevented, true);
    await finished;
    assert.equal(calls.requests.length, 1);
    const [{ href, options }] = calls.requests;
    assert.equal(href, action);
    assert.equal(options.headers[header], "1");
    assert.equal(options.mode, "same-origin");
    assert.equal(options.credentials, "omit");
    assert.equal(options.redirect, "error");
    assert.deepEqual(calls.opened, [{
      eventType: "web_app_open_tg_link", eventData: { path_full: target.slice("https://t.me".length) },
    }]);
    assert.deepEqual(calls.navigations, []);
  });
}

test("ordinary browsers, channel links and modified clicks keep the normal link", () => {
  const browser = fixture({ bridge: null });
  assert.equal(browser.click().event.defaultPrevented, false);
  assert.equal(browser.calls.requests.length, 0);

  const { click, calls } = fixture();
  for (const options of [{ ctrlKey: true }, { metaKey: true }, { shiftKey: true }, { button: 1 }, { isTrusted: false }]) {
    assert.equal(click(options).event.defaultPrevented, false);
  }
  assert.equal(click({}, { href: action.replace(/seller$/, "channel") }).event.defaultPrevented, false);
  assert.equal(calls.requests.length, 0);
});

test("a rejected draft or failed bridge falls back to the same-origin link", async () => {
  for (const options of [
    { fetch: () => reply(404) }, // The listing may have disappeared since it was rendered.
    { fetch: () => reply(204, target.replace("t.me", "other.test")) },
    { fetch: () => reply(204, "https://t.me/seller_demo") },
    { bridge: "broken" },
  ]) {
    const { click, calls } = fixture(options);
    await click().finished;
    assert.deepEqual(calls.opened, []);
    assert.deepEqual(calls.navigations, [action]);
  }
});

test("leaving the product cancels a pending resolution and does not open a stale chat", async () => {
  const controller = new AbortController();
  let resolve;
  const waiting = new Promise(done => { resolve = done; });
  const { click, calls } = fixture({ signal: controller.signal, fetch: () => waiting });
  const { finished } = click();
  assert.equal(click().event.defaultPrevented, true);
  assert.equal(calls.requests.length, 1);
  controller.abort();
  assert.equal(calls.requests[0].options.signal.aborted, true);
  resolve(reply());
  await finished;
  assert.deepEqual(calls.opened, []);
  assert.deepEqual(calls.navigations, []);
});
