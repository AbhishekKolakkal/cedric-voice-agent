"""Visitor input on the CRM page: validation, rate limits and the page guard.

The visitor watches the CRM as a video and, on their turn, may click, scroll
and type in it. Everything here is enforced on the agent side:

  * `validate_event` accepts only well-formed clicks / scrolls / keys inside
    the viewport, and only a few Ctrl/Meta shortcuts (no save shortcut).
  * `RateLimiter` caps events per second (separately for clicks, scrolls, keys).
  * `GUARD_JS` is injected into every page. It blocks delete / remove / mass
    update / merge / export / import / send and similar actions, admin pages,
    and saving or editing records that are neither new nor created in this
    session. It is checked before each click (`checkPoint`) and also blocks
    the events themselves (capture listeners), only while the visitor acts.
The domain lock (route handler on the browser context) applies as always.
"""
from __future__ import annotations

import time
from typing import Any, Callable

DISABLED_MESSAGE = "That action is disabled in this demo."
NOT_YOURS_MESSAGE = "In this demo you can only change and save new records or ones created in this session."
TOO_FAST_MESSAGE = "A little slower, please."
MESSAGES = {"disabled": DISABLED_MESSAGE, "not_yours": NOT_YOURS_MESSAGE}

NAMED_KEYS = {"Enter", "Tab", "Backspace", "Delete", "Escape", "Home", "End", "PageUp", "PageDown",
              "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", " "}
MODIFIERS = {"Control", "Meta", "Alt", "Shift"}
# Ctrl/Meta shortcuts the visitor may use: select all, copy, paste, cut, undo, redo
SHORTCUT_KEYS = {"a", "c", "v", "x", "z", "y"}
MAX_SCROLL = 2000


def validate_event(ev: Any, viewport: dict) -> tuple[dict | None, str | None]:
    """A raw event from the page -> (normalized event, None) or (None, reason)."""
    if not isinstance(ev, dict):
        return None, "bad event"
    kind = ev.get("type")
    w, h = int(viewport.get("width", 1280)), int(viewport.get("height", 800))
    if kind in ("click", "scroll"):
        try:
            x, y = float(ev.get("x")), float(ev.get("y"))
        except (TypeError, ValueError):
            return None, "bad coordinates"
        if not (0 <= x < w and 0 <= y < h):
            return None, "outside the page"
        if kind == "click":
            button = ev.get("button", "left")
            if button not in ("left", "right", "middle"):
                return None, "bad button"
            if button != "left":
                return None, "only left clicks"
            return {"type": "click", "x": round(x), "y": round(y), "button": "left"}, None
        try:
            dx, dy = float(ev.get("dx", 0)), float(ev.get("dy", 0))
        except (TypeError, ValueError):
            return None, "bad scroll"
        clamp = lambda v: max(-MAX_SCROLL, min(MAX_SCROLL, v))
        return {"type": "scroll", "x": round(x), "y": round(y), "dx": clamp(dx), "dy": clamp(dy)}, None
    if kind == "key":
        key = ev.get("key")
        mods = ev.get("modifiers") or []
        if not isinstance(key, str) or not isinstance(mods, list) or not set(mods) <= MODIFIERS:
            return None, "bad key"
        printable = len(key) == 1 and key.isprintable()
        if not printable and key not in NAMED_KEYS:
            return None, "key not allowed"
        if "Alt" in mods:
            return None, "key not allowed"
        if {"Control", "Meta"} & set(mods):
            if key.lower() not in SHORTCUT_KEYS:
                # e.g. Ctrl+S / Ctrl+Enter (save), Ctrl+W, Ctrl+P
                return None, "shortcut not allowed"
        return {"type": "key", "key": key, "modifiers": [m for m in ("Control", "Meta", "Shift") if m in mods]}, None
    return None, "unknown event type"


def playwright_key(ev: dict) -> tuple[str, str]:
    """('type', 'ä') for plain characters, ('press', 'Control+a' / 'Shift+Tab') otherwise."""
    key, mods = ev["key"], ev.get("modifiers") or []
    if len(key) == 1 and not ({"Control", "Meta"} & set(mods)):
        return "type", key
    name = "Space" if key == " " else key
    return "press", "+".join([*mods, name])


class RateLimiter:
    """Token bucket: `rate` events per second, bursts up to `burst`."""

    def __init__(self, rate: float, burst: int, clock: Callable[[], float] = time.monotonic):
        self.rate, self.burst, self.clock = rate, burst, clock
        self.tokens = float(burst)
        self.at = clock()

    def allow(self) -> bool:
        now = self.clock()
        self.tokens = min(self.burst, self.tokens + (now - self.at) * self.rate)
        self.at = now
        if self.tokens >= 1:
            self.tokens -= 1
            return True
        return False


class InputLimits:
    """Per-session limits by event type (typing is faster than clicking)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.buckets = {"click": RateLimiter(3, 5, clock), "scroll": RateLimiter(10, 10, clock),
                        "key": RateLimiter(20, 40, clock)}

    def allow(self, kind: str) -> bool:
        bucket = self.buckets.get(kind)
        return bool(bucket and bucket.allow())


# --------------------------------------------------------------------------
# Injected into every page (context init script) and re-evaluated before each
# visitor action. Idempotent. While `visitor` is false it does nothing, so
# Cedric's own actions are never affected.
# --------------------------------------------------------------------------
GUARD_JS = r"""
(() => {
  // Reinstall if the document was replaced (document.open drops listeners),
  // keeping the state.
  const prev = window.__cedricGuard;
  if (prev) {
    prev._state.alive = false;
    window.dispatchEvent(new Event('cedric-guard-ping'));
    if (prev._state.alive) return;
  }
  // always disabled for the visitor (data-action values seen in EspoCRM)
  const DISABLED = new Set([
    'remove', 'delete', 'quickRemove', 'massRemove', 'massDelete', 'massUpdate', 'merge', 'massMerge',
    'export', 'massExport', 'import', 'convert', 'massConvert', 'send', 'sendEmail', 'composeEmail',
    'mailMerge', 'massEmail', 'removeRelated', 'unlinkRelated', 'massUnlink', 'unlinkAllRelated',
    'removeLink', 'savePreset', 'removePreset', 'post', 'printPdf', 'massPrintPdf', 'restoreDeleted',
    'massRecalculateFormula', 'massConvertCurrency', 'selectAllResult',
    'mailTo', 'dial', 'archiveEmail', 'createEmail', 'follow', 'unfollow', 'massFollow', 'massUnfollow',
  ]);
  const DISABLED_TEXT = /^(remove|delete|mass update|merge|export|import|unlink|send|send email|compose email|convert|remove filter|save filter)$/i;
  // change an existing record: only allowed for new records / this session's records
  const CHANGES = new Set([
    'edit', 'quickEdit', 'inlineEdit', 'inlineSave', 'save', 'saveAndContinueEditing', 'saveAndNew',
    'saveAndClose', 'selectRelated', 'createRelated', 'quickEditRelated', 'setPrimary', 'createActivity',
  ]);
  // inline edit on a detail page (pencil / its save button carry no data-action)
  const INLINE = '.inline-edit-link, .inline-save-link';
  const BLOCKED_ROUTE = /^#(Admin|Import|Preferences|User\/(edit|create)|Role|PortalRole|Team\/(edit|create)|EmailAccount|InboundEmail|ExternalAccount|LayoutSet|Webhook|AuthenticationProvider|Extension|ApiUser)\b/;
  const state = prev ? prev._state : { visitor: false, allowed: new Set(), blocked: null };

  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const recordOf = hash => {
    const m = /^#([A-Z][A-Za-z0-9]*)\/(view|edit)\/([A-Za-z0-9]+)/.exec(hash || '');
    return m ? { type: m[1], id: m[3] } : null;
  };
  const isCreate = hash => /^#[A-Z][A-Za-z0-9]*\/create\b/.test(hash || '');

  function label(el) {
    const t = clean(el.innerText || el.value || el.getAttribute('title') || el.getAttribute('aria-label'));
    return t.slice(0, 40);
  }

  // May this element change/save the record it belongs to? New records and
  // records created in this session (state.allowed) only.
  function mayChange(el, action) {
    const hrefRec = recordOf(el.getAttribute('href') || '');
    if (hrefRec) return state.allowed.has(hrefRec.id);                // row "Edit" links
    if (action === 'quickEdit') {
      const row = el.closest('[data-id]');
      return row ? state.allowed.has(row.getAttribute('data-id')) : false;
    }
    const modal = el.closest('.modal-dialog');
    if (modal && /^create\b/i.test(clean((modal.querySelector('.modal-title') || {}).innerText))) return true;
    if (isCreate(location.hash)) return true;
    const rec = recordOf(location.hash);
    if (rec) return state.allowed.has(rec.id);
    return true;          // list pages etc.: "Create X" makes a new record
  }

  // null if fine, else 'disabled' | 'not_yours'
  function check(start) {
    let el = start;
    for (let i = 0; el && i < 8; i++, el = el.parentElement) {
      if (!(el instanceof Element)) continue;
      const action = el.getAttribute('data-action') || '';
      const name = el.getAttribute('data-name') || '';
      const href = el.getAttribute('href') || '';
      const clickable = el.matches('a, button, [role="button"], [data-action], input[type="submit"]');
      if (!clickable) continue;
      if (DISABLED.has(action)) return 'disabled';
      if (href && BLOCKED_ROUTE.test(href)) return 'disabled';
      if (el.matches('a, button, [role="button"]') && DISABLED_TEXT.test(label(el))) return 'disabled';
      const saving = CHANGES.has(action) || el.matches(INLINE) || (el.matches('button') && name === 'save')
        || /^#[A-Z][A-Za-z0-9]*\/edit\//.test(href);
      if (saving && !mayChange(el, action)) return 'not_yours';
      return null;        // the nearest clickable decides
    }
    return null;
  }

  function checkPoint(x, y) {
    const el = document.elementFromPoint(x, y);
    return el ? check(el) : null;
  }

  function describePoint(x, y) {
    let el = document.elementFromPoint(x, y);
    for (let i = 0; el && i < 6; i++, el = el.parentElement) {
      if (el.matches && el.matches('a, button, [role="button"], [data-action], input, textarea, select, label, th, td, li')) {
        const name = el.getAttribute('data-name');
        return { tag: el.tagName.toLowerCase(), label: label(el), name: name || null,
                 field: (el.closest('.cell[data-name]') || {}).getAttribute
                   ? el.closest('.cell[data-name]').getAttribute('data-name') : null };
      }
    }
    return null;
  }

  function checkKey(key, mods) {
    const ctrl = mods.includes('Control') || mods.includes('Meta');
    if (ctrl && (key === 'Enter' || key.toLowerCase() === 's') && !mayChange(document.body, 'save')) return 'not_yours';
    // Enter on a focused Save / Remove button acts like a click
    if (key === 'Enter' || key === ' ') {
      const el = document.activeElement;
      if (el && el !== document.body) return check(el);
    }
    return null;
  }

  function block(e, reason, el) {
    e.preventDefault();
    e.stopImmediatePropagation();
    state.blocked = { reason, label: el ? label(el) : '', at: Date.now() };
  }

  for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click', 'dblclick', 'auxclick', 'submit']) {
    window.addEventListener(type, e => {
      if (!state.visitor) return;
      let reason = check(e.target);
      // two quick clicks on a field of a detail page start an inline edit
      if (!reason && type === 'dblclick' && e.target instanceof Element) {
        const cell = e.target.closest('.cell[data-name]');
        if (cell && !mayChange(cell, 'inlineEdit')) reason = 'not_yours';
      }
      if (reason) block(e, reason, e.target);
    }, true);
  }
  window.addEventListener('keydown', e => {
    if (!state.visitor) return;
    const mods = [e.ctrlKey && 'Control', e.metaKey && 'Meta'].filter(Boolean);
    const reason = checkKey(e.key, mods);
    if (reason) block(e, reason, document.activeElement);
  }, true);

  window.addEventListener('cedric-guard-ping', () => { state.alive = true; });

  window.__cedricGuard = {
    _state: state,
    set(visitor, allowed) { state.visitor = !!visitor; state.allowed = new Set(allowed || []); },
    check, checkPoint, checkKey, describePoint,
    blockedRoute() { return BLOCKED_ROUTE.test(location.hash) ? location.hash : null; },
    takeBlocked() { const b = state.blocked; state.blocked = null; return b; },
  };
})();
"""
