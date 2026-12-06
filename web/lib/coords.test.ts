// node --experimental-strip-types --test lib/coords.test.ts
import { test } from "node:test";
import assert from "node:assert/strict";
import { contentBox, keyInput, toViewport, wheelPixels } from "./coords.ts";

const VIEW = { width: 1280, height: 800 };
const VIDEO = { width: 1280, height: 800 };

test("exact fit maps 1:1 and scales", () => {
  const el = { left: 10, top: 20, width: 640, height: 400 };
  assert.deepEqual(toViewport({ x: 10, y: 20 }, el, VIDEO, VIEW), { x: 0, y: 0 });
  assert.deepEqual(toViewport({ x: 330, y: 220 }, el, VIDEO, VIEW), { x: 640, y: 400 });
  assert.deepEqual(toViewport({ x: 649.9, y: 419.9 }, el, VIDEO, VIEW), { x: 1279, y: 799 });
});

test("wide element: bars left and right are ignored", () => {
  const el = { left: 0, top: 0, width: 1000, height: 400 };          // picture 640x400, bars of 180
  assert.deepEqual(contentBox(el, VIDEO), { left: 180, top: 0, width: 640, height: 400 });
  assert.equal(toViewport({ x: 100, y: 200 }, el, VIDEO, VIEW), null);
  assert.equal(toViewport({ x: 830, y: 200 }, el, VIDEO, VIEW), null);
  assert.deepEqual(toViewport({ x: 180, y: 0 }, el, VIDEO, VIEW), { x: 0, y: 0 });
  assert.deepEqual(toViewport({ x: 500, y: 200 }, el, VIDEO, VIEW), { x: 640, y: 400 });
});

test("tall element: bars top and bottom are ignored", () => {
  const el = { left: 0, top: 100, width: 320, height: 600 };          // picture 320x200, bars of 200
  assert.equal(toViewport({ x: 160, y: 150 }, el, VIDEO, VIEW), null);
  assert.equal(toViewport({ x: 160, y: 520 }, el, VIDEO, VIEW), null);
  assert.deepEqual(toViewport({ x: 160, y: 400 }, el, VIDEO, VIEW), { x: 640, y: 400 });
  assert.deepEqual(toViewport({ x: 32, y: 340 }, el, VIDEO, VIEW), { x: 128, y: 160 });  // picture starts at y=300
});

test("a downscaled stream still maps to the full viewport", () => {
  const el = { left: 0, top: 0, width: 960, height: 600 };
  const small = { width: 640, height: 400 };                           // encoder sent a smaller frame
  assert.deepEqual(toViewport({ x: 480, y: 300 }, el, small, VIEW), { x: 640, y: 400 });
});

test("no video yet: nothing maps", () => {
  assert.equal(toViewport({ x: 1, y: 1 }, { left: 0, top: 0, width: 100, height: 100 }, { width: 0, height: 0 }, VIEW), null);
});

test("wheel deltas in lines and pages become pixels", () => {
  assert.deepEqual(wheelPixels(0, 3, 1), { x: 0, y: 120 });
  assert.deepEqual(wheelPixels(0, 1, 2, 800), { x: 0, y: 800 });
  assert.deepEqual(wheelPixels(5, -50, 0), { x: 5, y: -50 });
});

test("key events", () => {
  const k = (key: string, m: Partial<{ ctrlKey: boolean; metaKey: boolean; altKey: boolean; shiftKey: boolean }> = {}) =>
    keyInput({ key, ctrlKey: false, metaKey: false, altKey: false, shiftKey: false, ...m });
  assert.deepEqual(k("a"), { type: "key", key: "a", modifiers: [] });
  assert.deepEqual(k("Ä", { shiftKey: true }), { type: "key", key: "Ä", modifiers: [] });
  assert.deepEqual(k("Tab", { shiftKey: true }), { type: "key", key: "Tab", modifiers: ["Shift"] });
  assert.deepEqual(k("z", { ctrlKey: true }), { type: "key", key: "z", modifiers: ["Control"] });
  assert.equal(k("Shift"), null);
  assert.equal(k("F5"), null);
  assert.equal(keyInput({ key: "a", ctrlKey: false, metaKey: false, altKey: false, shiftKey: false, isComposing: true }), null);
});
