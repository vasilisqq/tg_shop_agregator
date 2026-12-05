import assert from "node:assert/strict";
import { test } from "node:test";
import { bindPhotoSwipe, bindPhotoWheel, loopedIndex, swipeStep } from "../public/js/photo-swipe.mjs";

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

function wheel() {
  const region = new EventTarget();
  const steps = [];
  bindPhotoWheel(region, (step) => steps.push(step));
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
