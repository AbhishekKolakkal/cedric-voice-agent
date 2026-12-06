// Visitor input on the CRM video: map points on the displayed <video> to the
// agent's browser viewport, and turn DOM key events into the agent's key
// format. Pure functions (tested with `npm test`).

export type Rect = { left: number; top: number; width: number; height: number };
export type Size = { width: number; height: number };
export type Point = { x: number; y: number };

/**
 * Where the video picture actually is inside the element: with
 * object-fit: contain the picture is scaled to fit and centred, leaving
 * letterbox bars left/right or top/bottom.
 */
export function contentBox(element: Rect, video: Size): Rect {
  if (!video.width || !video.height || !element.width || !element.height) {
    return { left: element.left, top: element.top, width: 0, height: 0 };
  }
  const scale = Math.min(element.width / video.width, element.height / video.height);
  const width = video.width * scale;
  const height = video.height * scale;
  return {
    left: element.left + (element.width - width) / 2,
    top: element.top + (element.height - height) / 2,
    width,
    height,
  };
}

/**
 * A client (page) point -> viewport pixels of the agent's browser, or null
 * when the point is on a letterbox bar (outside the picture).
 * `video` is the stream's intrinsic size (it may be smaller than the
 * viewport when the encoder scales down; only its aspect ratio matters).
 */
export function toViewport(client: Point, element: Rect, video: Size, viewport: Size): Point | null {
  const box = contentBox(element, video);
  if (!box.width || !box.height) return null;
  const fx = (client.x - box.left) / box.width;
  const fy = (client.y - box.top) / box.height;
  if (fx < 0 || fy < 0 || fx >= 1 || fy >= 1) return null;
  return {
    x: Math.min(viewport.width - 1, Math.max(0, Math.round(fx * viewport.width))),
    y: Math.min(viewport.height - 1, Math.max(0, Math.round(fy * viewport.height))),
  };
}

/** Scroll deltas in pixels (wheel events may come in lines or pages). */
export function wheelPixels(deltaX: number, deltaY: number, deltaMode: number, pageHeight = 800): Point {
  const k = deltaMode === 1 ? 40 : deltaMode === 2 ? pageHeight : 1;
  return { x: deltaX * k, y: deltaY * k };
}

export type KeyInput = { type: "key"; key: string; modifiers: string[] };

const NAMED = new Set([
  "Enter", "Tab", "Backspace", "Delete", "Escape", "Home", "End", "PageUp", "PageDown",
  "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", " ",
]);

/** A keydown -> agent key input, or null for keys we don't send (modifiers alone, F-keys, IME). */
export function keyInput(e: { key: string; ctrlKey: boolean; metaKey: boolean; altKey: boolean; shiftKey: boolean; isComposing?: boolean }): KeyInput | null {
  if (e.isComposing) return null;
  const key = e.key;
  if (!key || ["Shift", "Control", "Alt", "Meta", "CapsLock", "Dead", "Unidentified"].includes(key)) return null;
  const printable = [...key].length === 1;
  if (!printable && !NAMED.has(key)) return null;
  const modifiers: string[] = [];
  if (e.ctrlKey) modifiers.push("Control");
  if (e.metaKey) modifiers.push("Meta");
  if (e.altKey) modifiers.push("Alt");
  // Shift is already in a printable character ("A", "!"); keep it for named keys (Shift+Tab)
  if (e.shiftKey && !printable) modifiers.push("Shift");
  return { type: "key", key: key === " " ? " " : key, modifiers };
}
