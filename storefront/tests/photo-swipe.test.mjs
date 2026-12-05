import assert from "node:assert/strict";
import { test } from "node:test";
import { bindFilmstripScroll, bindPhotoSwipe, bindPhotoWheel, loopedIndex, swipeStep } from "../public/js/photo-swipe.mjs";

test("photo navigation wraps both ways, including with only two shots", () => {
  assert.equal(loopedIndex(0, -1, 3), 2);
  assert.equal(loopedIndex(2, 1, 3), 0);
  assert.equal(loopedIndex(0, -1, 2), 1);
  assert.equal(loopedIndex(0, 1, 2), 1);
});

test("the swipe threshold adapts to the gallery width and accepts quick flicks", () => {
  assert.equal(swipeStep(-65, 600, 300), 0);
  assert.equal(swipeStep(-66, 600, 300), 1);
  assert.equal(swipeStep(96, 600, 900), -1);
  assert.equal(swipeStep(32, 60, 300), -1);
  assert.equal(swipeStep(-25, 30, 300), 0);
});

function wheel(bind = (region, move) => bindPhotoWheel(region, move)) {
  const region = new EventTarget();
  const steps = [];
  bind(region, (step) => steps.push(step));
  return {
    steps,
    leave: () => region.dispatchEvent(new Event("pointerleave")),
    scroll(at, deltaY, { cancelable = true, ...extra } = {}) {
      const event = new Event("wheel", { cancelable });
      Object.assign(event, { deltaX: 0, deltaY, deltaMode: 0, ...extra });
      Object.defineProperty(event, "timeStamp", { value: at });
      return region.dispatchEvent(event);
    },
  };
}

function filmstrip({ scrollWidth = 640, reducedMotion = false } = {}) {
  const frames = new Map();
  let time = 0;
  let id = 0;
  const view = {
    performance: { now: () => time },
    requestAnimationFrame(draw) { frames.set(++id, draw); return id; },
    cancelAnimationFrame: (id) => frames.delete(id),
  };
  const strip = Object.assign(new EventTarget(), {
    clientWidth: 320, scrollWidth, scrollLeft: 0, ownerDocument: { defaultView: view },
  });
  let motion;
  const { scroll } = wheel((region) => { motion = bindFilmstripScroll(region, strip, { matches: reducedMotion }); });
  function tick() {
    time += 16;
    const ready = [...frames.values()];
    frames.clear();
    for (const draw of ready) draw(time);
  }
  function settle() {
    const positions = [];
    for (let i = 0; frames.size && i < 60; i++) {
      tick();
      positions.push(strip.scrollLeft);
    }
    assert.equal(frames.size, 0);
    return positions;
  }
  return { strip, scroll, ...motion, tick, settle, get pending() { return frames.size; } };
}

test("the filmstrip eases into and out of a mouse wheel step", () => {
  const { strip, scroll, settle } = filmstrip();
  assert.equal(scroll(0, 120), false);
  assert.equal(strip.scrollLeft, 0);
  const positions = [0, ...settle()];
  const steps = positions.slice(1).map((position, i) => position - positions[i]);
  assert.equal(positions.at(-1), 120);
  assert.ok(steps.length > 10 && steps.every((step) => step > 0 && step < 20));
  assert.ok(steps[0] < steps[3] && steps.at(-1) < steps[3]);
});

test("the filmstrip adds rapid wheel deltas to one destination without photo snapping", () => {
  const f = filmstrip();
  const { strip, scroll, tick, settle } = f;
  assert.equal(scroll(0, 13), false);
  tick();
  assert.ok(strip.scrollLeft > 0 && strip.scrollLeft < 13);
  assert.equal(scroll(16, 17), false);
  assert.equal(scroll(16, 2, { deltaX: -12 }), false);
  assert.equal(scroll(16, 1, { deltaMode: 1 }), false);
  assert.equal(f.pending, 1);
  settle();
  assert.equal(strip.scrollLeft, 34);
});

test("reversing the filmstrip brakes without overshooting the new position", () => {
  const { strip, scroll, tick, settle } = filmstrip();
  scroll(0, 150);
  for (let i = 0; i < 6; i++) tick();
  const at = strip.scrollLeft;
  assert.ok(at > 25 && at < 150);
  scroll(96, -125);
  const positions = [at, ...settle()];
  assert.equal(positions.at(-1), 25);
  assert.ok(positions.every((position, i) => position >= 25 && (!i || position <= positions[i - 1])));
});

test("filmstrip wheel input does not trap zoom, single photos, or scrolling past an edge", () => {
  const { strip, scroll, settle } = filmstrip({ scrollWidth: 550 });
  assert.equal(scroll(0, -30), true);
  assert.equal(scroll(20, 80, { ctrlKey: true }), true);
  assert.equal(strip.scrollLeft, 0);
  assert.equal(scroll(40, 1, { deltaMode: 2 }), false);
  settle();
  assert.equal(strip.scrollLeft, 230);
  assert.equal(scroll(60, 100), true);
  assert.equal(scroll(80, -100), false);
  settle();
  assert.equal(strip.scrollLeft, 130);
  strip.scrollLeft = 0;
  strip.scrollWidth = strip.clientWidth;
  assert.equal(scroll(100, 80), true);
});

test("the filmstrip lets direct and native input interrupt animation", () => {
  const f = filmstrip();
  const { strip, scroll, moveBy, tick } = f;
  scroll(0, 120);
  tick();
  const at = strip.scrollLeft;
  strip.dispatchEvent(new Event("pointerdown"));
  tick();
  assert.equal(f.pending, 0);
  assert.equal(strip.scrollLeft, at);

  moveBy(150);
  tick();
  strip.scrollLeft = 200;
  tick();
  assert.equal(f.pending, 0);
  assert.equal(strip.scrollLeft, 200);
});

test("reduced motion keeps wheel and arrow distances but skips animation", () => {
  const f = filmstrip({ reducedMotion: true });
  const { strip, scroll, moveBy } = f;
  assert.equal(scroll(0, 13), false);
  assert.equal(strip.scrollLeft, 13);
  assert.equal(moveBy(120), true);
  assert.equal(strip.scrollLeft, 133);
  assert.equal(f.pending, 0);
});
test("a trackpad burst accumulates small deltas and ignores momentum after one photo", () => {
  const { steps, scroll } = wheel();
  assert.equal(scroll(0, 12), false);
  assert.deepEqual(steps, []);
  scroll(20, 22);
  scroll(100, 80);
  assert.equal(scroll(210, 60), false);
  assert.deepEqual(steps, [1]);
  scroll(420, 100);
  assert.deepEqual(steps, [1, 1]);
});

test("wheel navigation handles direction changes, line and page units, and leaving the gallery", () => {
  const { steps, scroll, leave } = wheel();
  scroll(0, 1, { deltaMode: 1 });
  scroll(30, 4, { deltaX: -70 });
  scroll(60, -1, { deltaMode: 2 });
  assert.deepEqual(steps, [1, -1]);
  leave();
  scroll(70, -1, { deltaMode: 2 });
  assert.deepEqual(steps, [1, -1, -1]);
});

test("wheel navigation doesn't intercept zoom or canceled and zero-motion events", () => {
  const { steps, scroll } = wheel();
  assert.equal(scroll(0, 120, { ctrlKey: true }), true);
  assert.equal(scroll(20, 120, { metaKey: true }), true);
  assert.equal(scroll(40, 120, { altKey: true }), true);
  assert.equal(scroll(50, 120, { cancelable: false }), true);
  assert.equal(scroll(60, 0), true);
  assert.deepEqual(steps, []);
});

function gesture() {
  const stage = Object.assign(new EventTarget(), { clientWidth: 300 });
  const actions = [];
  bindPhotoSwipe(stage, {
    start: () => { actions.push("start"); return true; },
    drag: (distance) => actions.push(distance),
    snap: (step) => actions.push(`snap ${step}`),
  });
  stage.addEventListener("click", () => actions.push("click"));
  return {
    actions,
    send(type, x, y, at, extra = {}) {
      const event = new Event(type, { cancelable: true });
      Object.assign(event, {
        pointerId: 1, pointerType: "touch", isPrimary: true, clientX: x, clientY: y, detail: 1, ...extra,
      });
      Object.defineProperty(event, "timeStamp", { value: at });
      return stage.dispatchEvent(event);
    },
  };
}

test("the slide follows the horizontal drag, while a subsequent tap still works", () => {
  const { send, actions } = gesture();
  send("pointerdown", 190, 100, 0);
  send("pointermove", 160, 100, 50);
  send("pointermove", 100, 102, 180);
  send("pointerup", 90, 103, 200);
  assert.equal(send("click"), false);
  assert.deepEqual(actions, ["start", -30, -90, -100, "snap 1"]);

  send("pointerdown", 110, 103, 250);
  send("pointerup", 110, 103, 280);
  assert.equal(send("click"), true);
  assert.equal(actions.at(-1), "click");
});

test("a vertical scroll is ignored and a second finger cancels a slide", () => {
  const { send, actions } = gesture();
  send("pointerdown", 90, 240, 0);
  send("pointermove", 93, 220, 60);
  send("pointermove", 160, 140, 120);
  send("pointerup", 160, 140, 150);
  assert.deepEqual(actions, []);

  send("pointerdown", 100, 110, 200);
  send("pointermove", 180, 104, 240);
  send("pointerdown", 205, 130, 260, { pointerId: 2, isPrimary: false });
  send("pointerup", 180, 104, 300);
  assert.equal(send("click"), false);
  assert.deepEqual(actions, ["start", 80, "snap 0"]);
});
