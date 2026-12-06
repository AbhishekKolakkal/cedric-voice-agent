"""Browser control for the EspoCRM public demo (sync Playwright).

Every public function returns the same shape:

    {"ok": bool, "did": str,
     "screen": {"page": str, "values": dict, "errors": list, "buttons": list}}

"screen" is always read back from the live page after the action:
  - page:    the SPA route (location.hash without "#"), e.g. "Contact/create",
             or "login" when the login form is showing.
  - values:  on a create/edit form of a type in the software map: every form
             field from the map (empty ones too) as shown in its widget
             (linkMultiple -> list of names). Elsewhere: non-empty displayed
             values of the main record.
  - errors:  validation popovers, invalid cells, red alerts, open dialogs and
             blocked navigations.
  - buttons: visible action buttons as {"role", "label"} (record buttons,
             page-header buttons, dialog buttons).

Field handling is driven by knowledge/software.json (type, part_of, options,
read_only, site dateFormat); see fill_field.

Safety rules:
  - Only the configured CRM host can be navigated to; anything else is refused
    (both before calling goto and by a route handler that aborts any other
    navigation request, including links and popups).
  - There are deliberately no delete, mass-update or email functions here.
"""
from __future__ import annotations

import functools
import re
import time
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import (
    Browser,
    BrowserContext,
    Error as PlaywrightError,
    Page,
    Playwright,
    Route,
    TimeoutError as PlaywrightTimeout,
    sync_playwright,
)

from app.browser.values import (
    iso_to_site_date,
    match_option,
    pick_link_candidate,
    site_date_to_iso,
)
from app.browser.visitor import GUARD_JS, MESSAGES as VISITOR_MESSAGES, playwright_key as visitor_key
from app.config import ROOT, load_config
from app.knowledge.store import JsonKnowledgeStore, KnowledgeStore

Result = dict[str, Any]

# Field types fill_field can handle, by widget.
TEXT_TYPES = {"varchar", "text", "email", "phone", "url", "int", "float"}
NUMBER_TYPES = {"int", "float"}
LINK_TYPES = {"link", "linkMultiple"}

RECORD_TYPE_RE = re.compile(r"^[A-Z][A-Za-z0-9]*$")
FIELD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
VIEW_ROUTE_RE = re.compile(r"^([A-Z][A-Za-z0-9]*)/view/([A-Za-z0-9]+)$")
EDIT_ROUTE_RE = re.compile(r"^([A-Z][A-Za-z0-9]*)/(?:create|edit/[A-Za-z0-9]+)$")


# --------------------------------------------------------------------------
# Pure helpers (unit-tested without a browser)
# --------------------------------------------------------------------------

def is_allowed_url(url: str, allowed_host: str) -> bool:
    """True only for https URLs whose hostname is exactly the allowed host."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme == "https" and (parsed.hostname or "").lower() == allowed_host.lower()


def valid_record_type(record_type: str) -> bool:
    return bool(RECORD_TYPE_RE.match(record_type or ""))


def valid_field_name(field: str) -> bool:
    return bool(FIELD_RE.match(field or ""))


def expected_display_name(expected: dict) -> str:
    if expected.get("name"):
        return str(expected["name"]).strip()
    parts = [str(expected.get(k, "")).strip() for k in ("firstName", "lastName")]
    return " ".join(p for p in parts if p)


def entries_match(field: str, actual: Any, expected: list[dict]) -> bool:
    """emailAddressData / phoneNumberData: every expected entry is in the record
    (emails ignoring case, phones by digits), with its type and primary flag."""
    key = "emailAddress" if field.startswith("email") else "phoneNumber"
    if key == "emailAddress":
        norm = lambda v: str(v or "").strip().lower()
    else:
        norm = lambda v: re.sub(r"\D", "", str(v or ""))
    actual = actual if isinstance(actual, list) else []
    for e in expected:
        hit = next((a for a in actual if norm(a.get(key)) == norm(e.get(key))), None)
        if hit is None:
            return False
        if e.get("type") and hit.get("type") != e["type"]:
            return False
        if e.get("primary") and not hit.get("primary"):
            return False
    return True


def link_columns_match(columns: Any, names: Any, expected: dict[str, dict]) -> list[str]:
    """Compare the API's <field>Columns ({id: {col: value}}) and <field>Names
    ({id: name}) with {linked name: {col: value}}. Returns the mismatches."""
    columns = columns if isinstance(columns, dict) else {}
    names = names if isinstance(names, dict) else {}
    by_name = {str(n).strip().lower(): i for i, n in names.items()}
    problems = []
    for name, cols in expected.items():
        rid = by_name.get(str(name).strip().lower())
        if rid is None:
            problems.append(f"{name!r} is not linked")
            continue
        got = columns.get(rid) or {}
        for col, want in cols.items():
            have = got.get(col)
            if isinstance(want, bool):
                same = bool(have) == want
            else:
                same = str(have or "").strip() == str(want or "").strip()
            if not same:
                problems.append(f"{name} {col}: expected {want!r}, got {have!r}")
    return problems


def values_match(field: str, actual: Any, expected: Any) -> bool:
    if field.endswith("Data") and isinstance(expected, list):
        return entries_match(field, actual, expected)
    a = "" if actual is None else str(actual).strip()
    e = "" if expected is None else str(expected).strip()
    if "email" in field.lower():
        return a.lower() == e.lower()
    return a == e


# --------------------------------------------------------------------------
# In-page JavaScript
# --------------------------------------------------------------------------

READ_SCREEN_JS = r"""
() => {
  const visible = e => !!(e && (e.offsetWidth || e.offsetHeight || e.getClientRects().length));
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();

  const loginForm = document.querySelector('#login-form');
  const hash = location.hash.replace(/^#/, '');
  const page = visible(loginForm) ? 'login' : (hash || 'Home');

  const values = {};
  const record = document.querySelector('#main .record');
  if (record) {
    for (const cell of record.querySelectorAll('.cell[data-name]')) {
      if (!visible(cell)) continue;
      const name = cell.getAttribute('data-name');
      const named = [...cell.querySelectorAll('input[data-name], textarea[data-name]')]
        .filter(e => e.type !== 'hidden' && visible(e));
      const emails = [...cell.querySelectorAll('input.email-address')].filter(visible);
      const phones = [...cell.querySelectorAll('input.phone-number')].filter(visible);
      if (named.length) {
        for (const i of named) if (i.value) values[i.getAttribute('data-name')] = i.value;
      } else if (emails.length) {
        if (emails[0].value) values[name] = emails[0].value;
      } else if (phones.length) {
        if (phones[0].value) values[name] = phones[0].value;
      } else {
        const field = cell.querySelector('.field');
        const text = clean(field && field.innerText);
        if (text && text !== 'None') values[name] = text;
      }
    }
  }

  const errors = [];
  for (const p of document.querySelectorAll('.popover')) {
    if (visible(p)) errors.push('validation: ' + clean(p.innerText));
  }
  for (const c of document.querySelectorAll('#main .cell.has-error[data-name]')) {
    errors.push('invalid field: ' + c.getAttribute('data-name'));
  }
  for (const a of document.querySelectorAll('.alert-danger')) {
    if (visible(a) && clean(a.innerText)) errors.push('alert: ' + clean(a.innerText));
  }
  // The topmost dialog. Select lists and create forms are reported in
  // `dialog`; any other dialog (duplicate warning, confirmations) is an error.
  let dialog = null;
  const modals = [...document.querySelectorAll('.modal-dialog')].filter(visible);
  if (modals.length) {
    const m = modals[modals.length - 1];
    const title = clean((m.querySelector('.modal-title') || {}).innerText);
    const dbuttons = [...m.querySelectorAll('.modal-footer .btn, .modal-header .btn, .modal-body [data-action="showMore"]')]
      .filter(visible).map(b => ({role: b.getAttribute('data-name') || b.getAttribute('data-action') || '',
                                  label: clean(b.innerText) || clean(b.getAttribute('title'))}))
      .filter(b => b.role || b.label);
    const mrec = m.querySelector('.record');
    const mrows = [...m.querySelectorAll('tr.list-row')].filter(visible);
    const search = m.querySelector('input[data-name="textFilter"]');
    if (mrec) {
      const vals = {};
      for (const el of mrec.querySelectorAll('input[data-name], textarea[data-name], select[data-name]')) {
        if (el.type === 'hidden') continue;
        if (el.value) vals[el.getAttribute('data-name')] = clean(el.value).slice(0, 120);
      }
      for (const c of mrec.querySelectorAll('.cell[data-name]')) {
        const n = c.getAttribute('data-name');
        const e = c.querySelector('input.email-address, input.phone-number');
        if (e && e.value) vals[n] = e.value;
        const linked = [...c.querySelectorAll('.link-container .list-group-item')]
          .map(i => clean((i.querySelector('.link-item-name') || i.querySelector('.text') || i).textContent));
        if (linked.length) vals[n] = linked;
      }
      dialog = {kind: 'form', title, values: vals, buttons: dbuttons};
    } else if (search) {
      const cols = [...m.querySelectorAll('thead th[data-name]')]
        .map(th => [th.getAttribute('data-name'), clean(th.innerText)])
        .filter(([n, l]) => n && l && n !== 'r-checkbox').slice(0, 4);
      const more = m.querySelector('[data-action="showMore"]');
      const moreText = visible(more) ? clean(more.innerText) : '';
      dialog = {
        kind: 'select', title,
        search: search ? search.value : '',
        multiple: !!m.querySelector('tr.list-row input.record-checkbox'),
        columns: cols.map(c => c[1]),
        rows: mrows.slice(0, 10).map(r => {
          const o = {};
          for (const [n, l] of cols) {
            const td = r.querySelector('td[data-name="' + CSS.escape(n) + '"]');
            o[l] = td ? clean(td.innerText).slice(0, 60) : '';
          }
          const cb = r.querySelector('input.record-checkbox');
          if (cb && cb.checked) o.checked = true;
          return o;
        }),
        shown: mrows.length,
        more: moreText ? (parseInt((moreText.match(/\d+/) || [''])[0], 10) || true) : false,
        no_data: !mrows.length && /no data/i.test(m.innerText),
        buttons: dbuttons,
      };
    } else {
      dialog = {kind: 'message', title, text: clean(m.innerText).slice(0, 300), buttons: dbuttons};
      errors.push('dialog open: ' + clean(m.innerText).slice(0, 300));
    }
  }

  // An open form: a create/edit route, or a record page in in-place edit mode
  // (Edit on a record page keeps the #Type/view/<id> route). Detected by a
  // visible Save button in the main record.
  let form = null;
  const rec = document.querySelector('#main .record');
  const editing = rec && [...rec.querySelectorAll('button[data-action="save"]')].some(visible);
  const fm = hash.match(/^([A-Z][A-Za-z0-9]*)\/(create|edit\/([A-Za-z0-9]+)|view\/([A-Za-z0-9]+))$/);
  if (editing && fm) {
    form = {record_type: fm[1], mode: fm[2] === 'create' ? 'create' : 'edit', record_id: fm[3] || fm[4] || null};
  }

  // A record list: column labels and the first rows (untrusted text, capped).
  let list = null;
  const lc = document.querySelector('#main .list-container');
  if (lc && /^[A-Z][A-Za-z0-9]*$/.test(hash)) {
    const cols = [...lc.querySelectorAll('thead th[data-name]')]
      .map(th => [th.getAttribute('data-name'), clean(th.innerText)])
      .filter(([n, l]) => n && l && n !== 'r-checkbox').slice(0, 5);
    const rows = [...lc.querySelectorAll('tr.list-row')];
    list = {
      columns: cols.map(c => c[1]),
      rows: rows.slice(0, 10).map(r => {
        const o = {};
        for (const [n, l] of cols) {
          const td = r.querySelector('td[data-name="' + CSS.escape(n) + '"]');
          o[l] = td ? clean(td.innerText).slice(0, 60) : '';
        }
        return o;
      }),
      shown: rows.length,
      more: visible(document.querySelector('#main .show-more')),
    };
  }

  const buttons = [];
  const seen = new Set();
  const selectors = [
    '#main .detail-button-container .btn',
    '#main .page-header .header-buttons .btn',
    '.modal-dialog .modal-footer .btn',
  ];
  for (const el of document.querySelectorAll(selectors.join(','))) {
    if (seen.has(el) || !visible(el)) continue;
    seen.add(el);
    const role = el.getAttribute('data-action') || el.getAttribute('data-name') || '';
    const label = clean(el.innerText) || clean(el.getAttribute('title'));
    if (!role && !label) continue;   // icon-only dropdown toggles
    buttons.push({role: role || 'link', label});
  }
  const out = {page, values, errors, buttons};
  if (form) out.form = form;
  if (dialog) out.dialog = dialog;
  if (list) out.list = list;
  return out;
}
"""

# Values of the given form fields, read from their widgets inside the parent cell.
READ_FORM_JS = r"""
(fields) => {
  const visible = e => !!(e && (e.offsetWidth || e.offsetHeight || e.getClientRects().length));
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const root = document.querySelector('#main .record');
  const out = {};
  if (!root) return out;
  for (const f of fields) {
    const cell = root.querySelector('.cell[data-name="' + CSS.escape(f.part_of || f.name) + '"]');
    if (!cell || !visible(cell)) continue;
    const one = s => cell.querySelector(s);
    const named = 'input[data-name="' + CSS.escape(f.name) + '"], textarea[data-name="' + CSS.escape(f.name)
      + '"], select[data-name="' + CSS.escape(f.name) + '"]';
    let el = null;
    if (f.type === 'linkMultiple') {
      // items show their name in .link-item-name (Accounts) or span.text (Teams)
      out[f.name] = [...cell.querySelectorAll('.link-container .list-group-item')]
        .map(i => clean((i.querySelector('.link-item-name') || i.querySelector('.text') || i).textContent));
      continue;
    }
    if (f.type === 'email' || f.type === 'phone') {
      // the primary entry (the first one when there is only one)
      const inputs = [...cell.querySelectorAll(f.type === 'email' ? 'input.email-address' : 'input.phone-number')];
      const prim = inputs.find(i => {
        const b = i.closest('.input-group').querySelector('button[data-property-type="primary"]');
        return b && b.classList.contains('active');
      });
      el = prim || inputs[0] || null;
    }
    else if (f.type === 'link') el = one('input.main-element');
    else el = one(named);
    out[f.name] = el ? el.value : null;
  }
  return out;
}
"""

# All entries of multi-entry fields (email, phone): value, phone type, primary.
READ_LINK_COLUMNS_JS = r"""
(fields) => {
  // Per-link values of linkMultiple fields (e.g. a contact's title and
  // "Inactive" at each linked account). Link names are untrusted, capped.
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const root = document.querySelector('#main .record');
  const out = {};
  if (!root) return out;
  for (const f of fields) {
    const cell = root.querySelector('.cell[data-name="' + CSS.escape(f.name) + '"]');
    if (!cell) continue;
    const items = [...cell.querySelectorAll('.link-container .list-group-item')];
    const rows = items.map(it => {
      const nameEl = it.querySelector('.link-item-name') || it.querySelector('.text') || it;
      const row = {name: clean(nameEl.textContent).slice(0, 60), id: it.getAttribute('data-id') || ''};
      for (const c of f.columns) {
        const input = it.querySelector('input[data-column="' + CSS.escape(c.name) + '"], '
                                       + 'select[data-column="' + CSS.escape(c.name) + '"]');
        const toggle = it.querySelector('[data-action="toggleBoolColumn"][data-column="' + CSS.escape(c.name) + '"]');
        if (input) row[c.name] = clean(input.value).slice(0, 120);
        else if (toggle) {
          const icon = toggle.querySelector('.check-icon');
          row[c.name] = !!icon && !icon.classList.contains('hidden');
        }
      }
      return row;
    });
    if (rows.length) out[f.name] = rows;
  }
  return out;
}
"""

READ_ENTRIES_JS = r"""
(fields) => {
  const root = document.querySelector('#main .record');
  const out = {};
  if (!root) return out;
  for (const f of fields) {
    const cell = root.querySelector('.cell[data-name="' + CSS.escape(f.name) + '"]');
    if (!cell) continue;
    const sel = f.type === 'email' ? 'input.email-address' : 'input.phone-number';
    out[f.name] = [...cell.querySelectorAll(sel)].map(i => {
      const block = i.closest('.input-group');
      const prim = block.querySelector('button[data-property-type="primary"]');
      const type = block.querySelector('select[data-property-type="type"]');
      const e = {value: i.value, primary: !!(prim && prim.classList.contains('active'))};
      if (type) e.type = type.value;
      return e;
    }).filter(e => e.value);
  }
  return out;
}
"""

LEAVE_DIALOG = ".dialog-confirm:visible"

FORM_JS = r"""
() => {
  const vis = e => !!(e && (e.offsetWidth || e.offsetHeight || e.getClientRects().length));
  const hash = location.hash.replace(/^#/, '');
  const rec = document.querySelector('#main .record');
  const editing = rec && [...rec.querySelectorAll('button[data-action="save"]')].some(vis);
  const m = hash.match(/^([A-Z][A-Za-z0-9]*)\/(create|edit\/([A-Za-z0-9]+)|view\/([A-Za-z0-9]+))$/);
  if (!editing || !m) return null;
  return {record_type: m[1], mode: m[2] === 'create' ? 'create' : 'edit', record_id: m[3] || m[4] || null};
}
"""

# after a navigation from a form: either EspoCRM asks "leave the form?" or new content renders
LEFT_OR_ASKED_JS = r"""
() => {
  const vis = e => !!(e && (e.offsetWidth || e.offsetHeight || e.getClientRects().length));
  if ([...document.querySelectorAll('.dialog-confirm')].some(vis)) return 'asked';
  if ([...document.querySelectorAll('#main > *')].some(e => !e.hasAttribute('data-cedric-stale'))) return 'left';
  return false;
}
"""

LIST_ROWS_JS = r"""
() => !!document.querySelector('#main .list-container tr.list-row')
   || /no data/i.test((document.querySelector('#main .list-container') || {}).innerText || '')
"""

AUTOCOMPLETE_JS = """
() => [...document.querySelectorAll('.autocomplete-suggestions')]
  .filter(e => e.offsetWidth || e.offsetHeight)
  .flatMap(e => [...e.querySelectorAll('.autocomplete-suggestion')])
  .map(e => (e.textContent || '').replace(/\\s+/g, ' ').trim())
"""

CONFIRM_DIALOG = '.dialog-confirm:visible button[data-name="confirm"]'

LIST_READY_JS = """
(route) => location.hash === '#' + route
  && !!document.querySelector('#main .search-container')
  && !!document.querySelector('#main .list-container')
"""

# Non-record pages (Home, Calendar, Stream, ...): mark the current page content,
# then wait until EspoCRM has rendered new content for the new route.
MARK_STALE_JS = """
() => document.querySelectorAll('#main > *').forEach(e => e.setAttribute('data-cedric-stale', '1'))
"""

PAGE_READY_JS = """
(route) => location.hash === '#' + route
  && [...document.querySelectorAll('#main > *')].some(e => !e.hasAttribute('data-cedric-stale'))
"""

EDIT_READY_JS = """
(route) => {
  if (location.hash !== '#' + route) return false;
  const vis = e => !!(e && (e.offsetWidth || e.offsetHeight || e.getClientRects().length));
  const save = [...document.querySelectorAll('#main .record button[data-action="save"]')].some(vis);
  return save && !!document.querySelector('#main .record input[data-name]');
}
"""

EDIT_MODE_JS = """
(route) => {
  if (location.hash !== '#' + route) return false;
  const vis = e => !!(e && (e.offsetWidth || e.offsetHeight || e.getClientRects().length));
  return [...document.querySelectorAll('#main .record button[data-action="save"]')].some(vis)
    && !!document.querySelector('#main .record input[data-name]');
}
"""

DETAIL_READY_JS = """
(route) => {
  if (location.hash !== '#' + route) return false;
  const vis = e => !!(e && (e.offsetWidth || e.offsetHeight || e.getClientRects().length));
  return [...document.querySelectorAll('#main button[data-action="edit"]')].some(vis)
    && !!document.querySelector('#main .record .cell[data-name] .field');
}
"""

DUPLICATE_DIALOG_JS = """
() => {
  // the topmost dialog is a duplicate warning: a Create/Save button, but no form and no list
  const vis = e => !!(e && (e.offsetWidth || e.offsetHeight || e.getClientRects().length));
  const ms = [...document.querySelectorAll('.modal-dialog')].filter(vis);
  if (!ms.length) return false;
  const m = ms[ms.length - 1];
  return !m.querySelector('.record') && !m.querySelector('input[data-name="textFilter"]')
    && [...m.querySelectorAll('button[data-name="save"]')].some(vis);
}
"""

API_GET_PATH_JS = """
async (path) => {
  const r = await fetch(path, {method: 'GET', headers: {'Accept': 'application/json'}, credentials: 'same-origin'});
  const text = await r.text();
  let body = null;
  try { body = JSON.parse(text); } catch (e) { body = text.slice(0, 500); }
  return {status: r.status, body};
}
"""


# --------------------------------------------------------------------------
# Session
# --------------------------------------------------------------------------

def _safe(fn: Callable[..., Result]) -> Callable[..., Result]:
    """Turn Playwright exceptions into an ok=False result instead of raising.

    Before each action, persistent alerts left on screen by earlier, unrelated
    requests are closed (see _close_stale_alerts), so the action's errors only
    show what this action caused.
    """
    @functools.wraps(fn)
    def wrapper(self: "EspoBrowser", *args: Any, **kwargs: Any) -> Result:
        try:
            self._close_stale_alerts()
            return fn(self, *args, **kwargs)
        except (PlaywrightError, PlaywrightTimeout, PermissionError) as exc:
            msg = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            return self._result(False, f"{fn.__name__} failed: {msg}")
    return wrapper


class EspoBrowser:
    def __init__(self, config: dict | None = None):
        self.config = config or load_config()
        self.base_url: str = self.config["crm_base_url"].rstrip("/")
        self.allowed_host: str = urlparse(self.base_url).hostname or ""
        bcfg = self.config.get("browser", {})
        self.channel = bcfg.get("channel")
        self.headless = bool(bcfg.get("headless", False))
        vp = bcfg.get("viewport") or {}
        self.viewport = {"width": int(vp.get("width", 1280)), "height": int(vp.get("height", 800))}
        self._cdp = None                 # CDP session while the screencast runs
        self.slow_mo = int(bcfg.get("slow_mo_ms", 0))
        self.timeout = int(bcfg.get("timeout_ms", 20000))
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self.page: Page | None = None
        self._blocked: list[str] = []
        self._pending_extra: dict = {}
        self._notices: list[str] = []
        self._dialog: dict | None = None    # open select dialog {field, target, multiple, parent_type}
        self._quick: dict | None = None     # open create dialog {type, field, parent_type}
        self._knowledge: KnowledgeStore | None = None
        self.knowledge_path = ROOT / self.config.get("knowledge_path", "knowledge/software.json")

    @property
    def knowledge(self) -> KnowledgeStore:
        if self._knowledge is None:
            self._knowledge = JsonKnowledgeStore(self.knowledge_path)
        return self._knowledge

    # ---- lifecycle -------------------------------------------------------

    def _ensure_started(self) -> Page:
        if self.page and not self.page.is_closed():
            return self.page
        if self._pw is None:
            self._pw = sync_playwright().start()
        launch: dict[str, Any] = {"headless": self.headless, "slow_mo": self.slow_mo}
        if self.channel:
            launch["channel"] = self.channel
        self._browser = self._pw.chromium.launch(**launch)
        self._context = self._browser.new_context(viewport=self.viewport)
        self._context.set_default_timeout(self.timeout)
        self._context.route("**/*", self._guard_route)
        # Visitor guard (inactive until visitor_mode(True)): blocks remove /
        # mass update / ... and changes to records not created in this session.
        self._context.add_init_script(GUARD_JS)
        self.page = self._context.new_page()
        return self.page

    # ---- screencast (live video of the page) ------------------------------

    @property
    def screencast_active(self) -> bool:
        return self._cdp is not None

    def start_screencast(self, on_frame: Callable[[str, float], None], quality: int = 70) -> bool:
        """Stream the page as JPEG frames via Chrome's DevTools screencast.

        on_frame(base64_jpeg, captured_at) is called on the browser thread for
        every frame Chrome sends; Chrome only sends frames when the page
        repaints. Events are only delivered while this thread is inside a
        Playwright call, so the caller must keep pumping (see pump()).
        """
        if self.page is None or self.page.is_closed():
            return False
        self.stop_screencast()
        cdp = self.page.context.new_cdp_session(self.page)

        def frame(params: dict) -> None:
            try:
                cdp.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
            except PlaywrightError:
                return
            # Chrome's own capture time (seconds since epoch) when available
            on_frame(params["data"], (params.get("metadata") or {}).get("timestamp") or time.time())

        cdp.on("Page.screencastFrame", frame)
        cdp.send("Page.startScreencast", {"format": "jpeg", "quality": int(quality),
                                          "maxWidth": self.viewport["width"],
                                          "maxHeight": self.viewport["height"], "everyNthFrame": 1})
        self._cdp = cdp
        return True

    def stop_screencast(self) -> None:
        cdp, self._cdp = self._cdp, None
        if cdp is not None:
            try:
                cdp.send("Page.stopScreencast")
                cdp.detach()
            except PlaywrightError:
                pass

    def pump(self, ms: int = 15) -> None:
        """Let Playwright deliver pending events (screencast frames) for ~ms."""
        if self.page is not None and not self.page.is_closed():
            try:
                self.page.wait_for_timeout(ms)
            except PlaywrightError:
                pass

    def close(self) -> None:
        self.stop_screencast()
        for closer in (self._context, self._browser):
            try:
                if closer:
                    closer.close()
            except PlaywrightError:
                pass
        if self._pw:
            self._pw.stop()
        self._pw = self._browser = self._context = self.page = None

    # ---- navigation guard -----------------------------------------------

    def _guard_route(self, route: Route) -> None:
        req = route.request
        if req.is_navigation_request() and not is_allowed_url(req.url, self.allowed_host):
            self._blocked.append(req.url)
            route.abort("blockedbyclient")
        else:
            route.continue_()

    def _goto(self, url: str) -> None:
        if not is_allowed_url(url, self.allowed_host):
            raise PermissionError(f"refusing to navigate outside {self.allowed_host}: {url}")
        self._ensure_started().goto(url, wait_until="domcontentloaded")

    def _app_loaded(self) -> bool:
        page = self.page
        if not page or page.is_closed() or not is_allowed_url(page.url, self.allowed_host):
            return False
        return bool(page.evaluate("() => !!document.querySelector('#header #navbar')"))

    def _form(self) -> dict | None:
        """The open form ({record_type, mode, record_id}) or None."""
        if not self.page or self.page.is_closed():
            return None
        try:
            return self.page.evaluate(FORM_JS)
        except PlaywrightError:
            return None

    def _go_route(self, route: str, discard: bool = False) -> bool:
        """Navigate inside the SPA by hash (no reload); full load if not in the app yet.

        Leaving a form with unsaved changes makes EspoCRM ask "Are you sure you
        want to leave the form?". With discard=True that is answered Yes;
        otherwise Cancel, the form stays, and False is returned.
        """
        if not self._app_loaded():
            self._goto(f"{self.base_url}/#{route}")
            return True
        current = self.page.evaluate("() => location.hash")
        if current == "#" + route:
            # Same hash would not trigger the router; reload for a fresh view.
            return self._reload(discard)
        from_form = self._form() is not None
        if from_form:
            self.page.evaluate(MARK_STALE_JS)
        self.page.evaluate("(r) => { location.hash = r; }", "#" + route)
        if not from_form:
            return True
        try:
            outcome = self.page.wait_for_function(LEFT_OR_ASKED_JS, timeout=self.timeout).json_value()
        except PlaywrightTimeout:
            outcome = "left"
        if outcome != "asked":
            return True
        button = "confirm" if discard else "cancel"
        self.page.locator(f'{LEAVE_DIALOG} button[data-name="{button}"]').first.click()
        if not discard:
            self.page.wait_for_timeout(300)
        return discard

    def _reload(self, discard: bool = False) -> bool:
        """Reload the page; with unsaved changes the browser's "leave page?" prompt
        is accepted only when discard=True (otherwise the reload is cancelled)."""
        def on_dialog(d) -> None:
            try:
                d.accept() if discard else d.dismiss()
            except PlaywrightError:
                pass

        self.page.on("dialog", on_dialog)
        try:
            self.page.reload(wait_until="domcontentloaded", timeout=6000)
            return True
        except PlaywrightTimeout:
            return False
        finally:
            self.page.remove_listener("dialog", on_dialog)

    # ---- reading the screen ---------------------------------------------

    def _route(self) -> str:
        if not self.page or self.page.is_closed():
            return ""
        return self.page.evaluate("() => location.hash.replace(/^#/, '')")

    def _close_stale_alerts(self) -> None:
        """Close persistent ("closable") EspoCRM alerts that are already showing.

        EspoCRM shows e.g. "Timeout" as a closable alert that never hides by
        itself when any request exceeds its 60 s ajax timeout, including its own
        background polling (Notification/action/notReadCount every 10 s,
        PopupNotification every 15 s), which is slow on the shared demo. Left
        open, it showed up as an error in every later action. It is closed and
        reported once in screen.notices instead.
        """
        page = self.page
        if not page or page.is_closed():
            return
        try:
            alerts = page.locator("#notification.alert-closable:visible")
            for i in range(alerts.count()):
                a = alerts.nth(i)
                text = (a.locator(".message").inner_text() or "").strip()
                a.locator("button.close").click()
                self._notices.append(f"closed an alert left by an earlier request: {text!r}")
        except PlaywrightError:
            pass

    def _map_fields(self, record_type: str) -> list[dict]:
        try:
            return self.knowledge.get_fields(record_type)
        except (KeyError, FileNotFoundError):
            return []

    def _screen(self) -> dict:
        empty = {"page": "", "values": {}, "errors": [], "buttons": []}
        if not self.page or self.page.is_closed():
            screen = {**empty, "errors": ["browser is not open"]}
        else:
            try:
                screen = self.page.evaluate(READ_SCREEN_JS)
                form = screen.get("form")
                fields = self._map_fields(form["record_type"]) if form else []
                if fields:
                    screen["values"] = self.page.evaluate(READ_FORM_JS, [
                        {"name": f["name"], "part_of": f.get("part_of"), "type": f["type"]} for f in fields])
                    multi = [{"name": f["name"], "type": f["type"]} for f in fields if f["type"] in ("email", "phone")]
                    if multi:
                        screen["entries"] = self.page.evaluate(READ_ENTRIES_JS, multi)
                    with_cols = [{"name": f["name"], "columns": f["columns"]} for f in fields if f.get("columns")]
                    if with_cols:
                        cols = self.page.evaluate(READ_LINK_COLUMNS_JS, with_cols)
                        if cols:
                            screen["link_columns"] = cols
            except PlaywrightError as exc:
                screen = {**empty, "page": self.page.url, "errors": [f"could not read page: {exc}"]}
        if self._blocked:
            screen["errors"].extend(f"blocked navigation to {u}" for u in self._blocked)
            self._blocked.clear()
        screen["notices"], self._notices = self._notices, []
        return screen

    def _result(self, ok: bool, did: str) -> Result:
        return {"ok": ok, "did": did, "screen": self._screen()}

    def api_get(self, path: str) -> dict:
        """GET api/v1/... from inside the page (uses the session). Read-only by construction."""
        if not path.startswith("api/v1/") or "://" in path or ".." in path:
            raise ValueError(f"refusing API path {path!r}")
        return self.page.evaluate(API_GET_PATH_JS, path)

    def _wait(self, js: str, arg: Any = None, timeout: int | None = None) -> bool:
        try:
            self.page.wait_for_function(js, arg=arg, timeout=timeout or self.timeout)
            return True
        except PlaywrightTimeout:
            return False

    # ---- public actions -------------------------------------------------

    @_safe
    def open_demo(self) -> Result:
        self._goto(self.base_url + "/")
        page = self.page
        page.wait_for_selector("#login-form, #header #navbar", state="attached")
        logged_in_now = False
        if page.locator("#login-form").is_visible():
            page.locator("#btn-login").click()
            logged_in_now = True
        page.wait_for_selector("#header #navbar", state="attached")
        page.wait_for_selector("#login-form", state="detached")
        ok = self._app_loaded()
        did = "Opened the demo" + (" and logged in as the demo user" if logged_in_now else "")
        return self._result(ok, did if ok else "Opened the demo but the app did not finish loading")

    def _is_record_page(self, page: str) -> bool:
        try:
            info = self.knowledge.get_page_info(page)
        except FileNotFoundError:
            return True
        return bool(info and info.get("is_record"))

    UNSAVED = "The form has unsaved changes, so it stayed open (nothing was discarded)"

    @_safe
    def open_page(self, page: str, discard: bool = False) -> Result:
        """Open any menu page by its type: a record list ("Contact"), Home,
        Calendar, Stream, ... Record lists wait for the list and its first rows;
        other pages wait until new content replaces the previous page's content.
        Leaving a form with unsaved changes needs discard=True."""
        if not valid_record_type(page):
            return self._result(False, f"Refused: {page!r} is not a valid page name")
        if self._is_record_page(page):
            if not self._go_route(page, discard):
                return self._result(False, self.UNSAVED)
            ok = self._wait(LIST_READY_JS, page)
            if ok:
                self._wait(LIST_ROWS_JS, timeout=8000)   # rows arrive after the list frame
            return self._result(ok, f"Opened the {page} list" if ok else f"The {page} list did not load")
        if self._app_loaded():
            self.page.evaluate(MARK_STALE_JS)
        if not self._go_route(page, discard):
            return self._result(False, self.UNSAVED)
        ok = self._wait(PAGE_READY_JS, page)
        return self._result(ok, f"Opened the {page} page" if ok
                            else f"The {page} page did not load (it may not be available to this user)")

    @_safe
    def start_create(self, record_type: str, discard: bool = False) -> Result:
        if not valid_record_type(record_type):
            return self._result(False, f"Refused: {record_type!r} is not a valid record type")
        route = f"{record_type}/create"
        if not self._go_route(route, discard):
            return self._result(False, self.UNSAVED)
        ok = self._wait(EDIT_READY_JS, route)
        return self._result(ok, f"Opened a new {record_type} form" if ok
                            else f"The {record_type} create form did not load")

    @_safe
    def start_edit(self, record_type: str, record_id: str, discard: bool = False) -> Result:
        """Open a record's page and switch it to edit mode (EspoCRM edits in
        place: the route stays #Type/view/<id>)."""
        if not valid_record_type(record_type) or not re.fullmatch(r"[A-Za-z0-9]+", record_id or ""):
            return self._result(False, "Refused: invalid record type or id")
        route = f"{record_type}/view/{record_id}"
        if not self._go_route(route, discard):
            return self._result(False, self.UNSAVED)
        if not self._wait(DETAIL_READY_JS, route):
            return self._result(False, f"The {record_type} record did not load")
        self.page.locator('#main button[data-action="edit"]:visible').first.click()
        ok = self._wait(EDIT_MODE_JS, route)
        return self._result(ok, f"Opened {record_type} {record_id} for editing" if ok
                            else f"Could not switch {record_type} {record_id} to edit mode")

    @_safe
    def reload_page(self, discard: bool = False) -> Result:
        route = self._route()
        if not self._reload(discard):
            return self._result(False, "The form has unsaved changes, so the page was not reloaded")
        self.page.wait_for_selector("#header #navbar", state="attached")
        if EDIT_ROUTE_RE.match(route):
            ok = self._wait(EDIT_READY_JS, route)
        elif VIEW_ROUTE_RE.match(route):
            ok = self._wait(DETAIL_READY_JS, route)
        elif RECORD_TYPE_RE.match(route) and self._is_record_page(route):
            ok = self._wait(LIST_READY_JS, route)
            if ok:
                self._wait(LIST_ROWS_JS, timeout=8000)
        else:
            ok = self._wait("(r) => location.hash.replace(/^#/, '') === r && !!document.querySelector('#main > *')",
                            route)
        return self._result(ok, "Reloaded the page" if ok else "Reloaded, but the page did not finish loading")

    # ---- form fields ----------------------------------------------------

    def _resolve_field(self, record_type: str, field: str):
        """Return (meta, cell_locator, None) or (None, None, reason)."""
        if not valid_record_type(record_type):
            return None, None, f"Refused: {record_type!r} is not a valid record type"
        try:
            fields = self.knowledge.get_fields(record_type)
        except FileNotFoundError:
            return None, None, "knowledge/software.json is missing; run app.knowledge.build_software_map"
        except KeyError:
            return None, None, f"{record_type} is not in the software map"
        if not fields:
            return None, None, f"{record_type} has no form fields in the software map"
        want = (field or "").strip()
        meta = next((f for f in fields if f["name"] == want), None) or next(
            (f for f in fields if f["label"].lower() == want.lower()), None)
        if meta is None:
            names = ", ".join(f["name"] for f in fields)
            return None, None, f"Unknown field {field!r} for {record_type}. Fields: {names}"
        if meta.get("read_only"):
            return None, None, f"{meta['label']} ({meta['name']}) is read-only"

        quick = self._quick if self._quick_open() else None
        if quick:
            if quick["type"] != record_type:
                return None, None, f"The open dialog is a {quick['type']} form, not {record_type}"
        else:
            form = self._form()
            if not form or form["record_type"] != record_type:
                return None, None, f"Not on a {record_type} form (current page: #{self._route()})"
        root = self._form_root()
        # composite parts live in their parent cell; dialog forms list them directly
        for cell_name in dict.fromkeys([meta.get("part_of") or meta["name"], meta["name"]]):
            cell = root.locator(f'.cell[data-name="{cell_name}"]')
            if cell.count() and cell.first.is_visible():
                return meta, cell.first, None
        return None, None, f"{meta['label']} ({meta['name']}) is not on this form"

    # ---- dialogs ---------------------------------------------------------

    def _top_modal(self):
        return self.page.locator(".modal-dialog:visible").last

    def _quick_open(self) -> bool:
        """A create dialog (form inside a modal) is the topmost dialog."""
        if not self._quick or not self.page:
            return False
        try:
            return self.page.evaluate("""() => {
              const ms = [...document.querySelectorAll('.modal-dialog')].filter(e => e.offsetWidth || e.offsetHeight);
              return ms.length > 0 && !!ms[ms.length - 1].querySelector('.record');
            }""")
        except PlaywrightError:
            return False

    def _form_root(self):
        """The active form: a create dialog's record if one is open, else the page's."""
        if self._quick_open():
            return self._top_modal().locator(".record").first
        return self.page.locator("#main .record").first

    def _text_input(self, cell, meta):
        name, ftype = meta["name"], meta["type"]
        if ftype == "email":
            sel = "input.email-address:visible"
        elif ftype == "phone":
            sel = "input.phone-number:visible"
        else:
            sel = f'input[data-name="{name}"]:visible, textarea[data-name="{name}"]:visible'
        loc = cell.locator(sel)
        return loc.first if loc.count() else None

    @staticmethod
    def _same_text(ftype: str, actual: str, expected: str) -> bool:
        if ftype in NUMBER_TYPES:
            try:
                return float(actual.replace(",", "")) == float(str(expected).replace(",", ""))
            except ValueError:
                return False
        return actual.replace("\r\n", "\n") == str(expected).replace("\r\n", "\n")

    def _fill_text(self, cell, meta, value: str) -> tuple[bool, str]:
        loc = self._text_input(cell, meta)
        if loc is None:
            return False, f"Could not find the input for {meta['name']}"
        loc.fill(str(value))
        loc.dispatch_event("change")
        loc.blur()
        actual = loc.input_value()
        if self._same_text(meta["type"], actual, value):
            return True, f"Set {meta['name']} to {value!r}"
        return False, f"Tried to set {meta['name']} to {value!r} but it reads back {actual!r}"

    def _selectize_options(self, control) -> list:
        """Open a selectize dropdown and return its option locators."""
        control.locator(".selectize-input").click()
        opts = control.locator(".selectize-dropdown-content .option")
        opts.first.wait_for(state="visible", timeout=5000)
        return opts.all()

    def _select_enum(self, cell, meta, choice: str) -> tuple[bool, str]:
        name = meta["name"]
        select = cell.locator(f'select[data-name="{name}"]')
        if not select.count():
            return False, f"Could not find the dropdown for {name}"
        if "selectized" in (select.first.get_attribute("class") or ""):
            control = cell.locator(f'select[data-name="{name}"] + .selectize-control')
            target = next((o for o in self._selectize_options(control)
                           if o.get_attribute("data-value") == choice), None)
            if target is None:
                control.locator(".selectize-input input").press("Tab")   # close; never Escape
                return False, f"Option {choice!r} is not in the {name} dropdown on the page"
            target.click()
        else:
            select.first.select_option(value=choice)
        actual = select.first.input_value()
        return actual == choice, (f"Set {name} to {choice!r}" if actual == choice
                                  else f"Tried to set {name} to {choice!r} but it reads back {actual!r}")

    def _fill_enum(self, cell, meta, value: str) -> tuple[bool, str]:
        options = meta.get("options") or []
        choice = match_option(value, options)
        if choice is None:
            return False, (f"{value!r} is not an allowed {meta['label']}. "
                           f"Allowed options: {', '.join(options)}")
        ok, did = self._select_enum(cell, meta, choice)
        if ok and choice != value:
            did += f" (matched from {value!r})"
        return ok, did

    def _date_format(self) -> str | None:
        return self.knowledge.site_settings().get("dateFormat")

    def _type_date(self, cell, meta, text: str):
        """Type into a date input key by key (the datepicker parses keyup events;
        fill() alone gets overwritten by the picker's old date) and Tab out to
        close the picker. Escape must not be used: it cancels the whole form."""
        loc = cell.locator(f'input[data-name="{meta["name"]}"]').first
        loc.click()
        loc.press("Control+a")
        loc.press("Backspace")
        if text:
            loc.press_sequentially(text, delay=20)
        loc.press("Tab")
        return loc.input_value()

    def _fill_date(self, cell, meta, value: str) -> tuple[bool, str]:
        fmt = self._date_format()
        if not fmt:
            return False, "dateFormat is missing from the software map; rebuild it"
        try:
            text = iso_to_site_date(value, fmt)
        except ValueError:
            return False, f"{value!r} is not a valid ISO date (YYYY-MM-DD)"
        actual = self._type_date(cell, meta, text)
        back = site_date_to_iso(actual, fmt)
        if actual == text and back == str(value).strip():
            return True, f"Set {meta['name']} to {text!r} ({back}, format {fmt})"
        return False, f"Typed {text!r} into {meta['name']} but it reads back {actual!r} ({back})"

    def _link_input(self, cell):
        return cell.locator("input.main-element:visible").first

    @staticmethod
    def _cell_linked(cell) -> list[str]:
        """Names linked in a linkMultiple cell (.link-item-name or span.text items)."""
        return cell.evaluate("""c => [...c.querySelectorAll('.link-container .list-group-item')].map(i =>
            ((i.querySelector('.link-item-name') || i.querySelector('.text') || i).textContent || '')
              .replace(/\\u00a0/g, ' ').trim())""")

    def _linked_names(self, cell, meta) -> list[str]:
        if meta["type"] == "linkMultiple":
            return self._cell_linked(cell)
        value = self._link_input(cell).input_value().strip()
        return [value] if value else []

    def _fill_link(self, cell, meta, value: str) -> tuple[bool, str]:
        value = str(value).strip()
        if not value:
            return False, "Empty search text"
        if value.lower() in (n.lower() for n in self._linked_names(cell, meta)) and meta["type"] == "linkMultiple":
            return True, f"{value!r} is already linked in {meta['name']}"
        inp = self._link_input(cell)
        page = self.page

        def is_search(resp) -> bool:
            u = urlparse(resp.url)
            return (resp.request.method == "GET" and u.path.startswith("/api/v1/")
                    and parse_qs(u.query).get("q", [None])[0] == value)

        try:
            with page.expect_response(is_search, timeout=8000):
                inp.click()
                inp.fill("")
                inp.press_sequentially(value, delay=40)
        except PlaywrightTimeout:
            pass   # autocomplete may answer from its cache without a request
        page.wait_for_timeout(300)   # let the suggestion list render
        suggestions = page.evaluate(AUTOCOMPLETE_JS)
        choice, candidates, kind = pick_link_candidate(value, suggestions)
        if choice is None:
            inp.fill("")
            inp.press("Tab")
            label = meta["label"]
            if kind == "none":
                return False, f"No {label} matches {value!r}"
            # Never pick for the user: hand the candidates back so they can confirm or choose.
            self._pending_extra = {"needs_confirmation": {"field": meta["name"], "candidates": candidates}}
            if kind == "partial":
                return False, (f"No {label} is named exactly {value!r}; the only match is "
                               f"{candidates[0]!r}. Ask the user to confirm it")
            if kind == "duplicate":
                return False, f"Several {label} are named {value!r}; they can't be told apart here"
            return False, f"Several {label} match {value!r}; ask which one: " + "; ".join(candidates)
        page.locator(".autocomplete-suggestions:visible .autocomplete-suggestion").nth(
            suggestions.index(choice)).click()
        page.wait_for_timeout(200)
        linked = self._linked_names(cell, meta)
        if choice in linked:
            return True, f"Linked {meta['name']} to {choice!r}"
        return False, f"Selected {choice!r} but {meta['name']} reads back {linked}"

    @_safe
    def fill_field(self, record_type: str, field: str, value: Any, phone_type: str | None = None) -> Result:
        """Fill one form field using its type from the software map.

        varchar/text/email/phone/url/int/float: type and read back.
        enum: case-insensitive option match ("doctor"/"dr" -> "Dr.").
        date: ISO "YYYY-MM-DD", typed in the site's Settings.dateFormat.
        link/linkMultiple: search the autocomplete; select only an unambiguous
        match; never creates a related record.
        Composite parts (firstName, addressCity, ...) are found inside their
        parent cell (part_of).
        """
        self._pending_extra = {}
        meta, cell, reason = self._resolve_field(record_type, field)
        if reason:
            return self._result(False, reason)
        ftype = meta["type"]
        if phone_type and ftype != "phone":
            return self._result(False, f"{meta['label']} has no type to choose")
        if ftype in TEXT_TYPES:
            ok, did = self._fill_text(cell, meta, value)
            if ok and phone_type:
                ok, type_did = self._set_phone_type(meta, self._entry_block(cell, meta, 0), phone_type)
                did = f"{did}; {type_did}"
        elif ftype == "enum":
            ok, did = self._fill_enum(cell, meta, value)
        elif ftype == "date":
            ok, did = self._fill_date(cell, meta, value)
        elif ftype in LINK_TYPES:
            ok, did = self._fill_link(cell, meta, value)
        else:
            ok, did = False, f"{meta['label']} is a {ftype} field, which fill_field does not support yet"
        result = self._result(ok, did)
        result.update(self._pending_extra)   # e.g. needs_confirmation for link fields
        self._pending_extra = {}
        return result

    # ---- multi-entry fields (email / phone) ----------------------------------

    @staticmethod
    def _entry_selector(meta) -> str:
        return "input.email-address" if meta["type"] == "email" else "input.phone-number"

    def _entry_block(self, cell, meta, index: int):
        """The input-group of entry `index` (0-based) of an email/phone field."""
        return cell.locator(self._entry_selector(meta)).nth(index).locator(
            "xpath=ancestor::div[contains(concat(' ', normalize-space(@class), ' '), ' input-group ')][1]")

    def _set_phone_type(self, meta, block, phone_type: str) -> tuple[bool, str]:
        types = meta.get("phone_types") or ["Mobile", "Office", "Home", "Fax", "Other"]
        choice = match_option(phone_type, types)
        if choice is None:
            return False, f"{phone_type!r} is not a phone type. Allowed: {', '.join(types)}"
        control = block.locator('select[data-property-type="type"] + .selectize-control')
        target = next((o for o in self._selectize_options(control) if o.get_attribute("data-value") == choice), None)
        if target is None:
            control.locator(".selectize-input input").press("Tab")
            return False, f"Phone type {choice!r} is not offered on the page"
        target.click()
        actual = block.locator('select[data-property-type="type"]').input_value()
        return actual == choice, (f"type {choice}" if actual == choice else f"type reads back {actual!r}")

    def _set_primary(self, meta, cell, index: int) -> tuple[bool, str]:
        block = self._entry_block(cell, meta, index)
        button = block.locator('button[data-property-type="primary"]')
        if "active" in (button.get_attribute("class") or ""):
            return True, "already primary"
        if not button.is_visible():
            return False, "only one entry, so it is already the primary one"
        button.click()
        self.page.wait_for_timeout(150)
        ok = "active" in (button.get_attribute("class") or "")
        return ok, "marked as primary" if ok else "could not mark it as primary"

    def _multi_field(self, record_type: str, field: str):
        meta, cell, reason = self._resolve_field(record_type, field)
        if reason:
            return None, None, reason
        if meta["type"] not in ("email", "phone"):
            return None, None, f"{meta['label']} holds a single value; use fill_field"
        return meta, cell, None

    @_safe
    def set_link_column(self, record_type: str, field: str, record: str, column: str, value: Any) -> Result:
        """Set a per-link value on a linked record (e.g. the contact's title at
        AFP Supply, or Inactive there). The record must already be linked."""
        meta, cell, reason = self._resolve_field(record_type, field)
        if reason:
            return self._result(False, reason)
        col = next((c for c in meta.get("columns") or [] if c["name"] == column), None)
        if meta["type"] != "linkMultiple" or not col:
            names = ", ".join(c["name"] for c in meta.get("columns") or []) or "none"
            return self._result(False, f"{meta['label']} has no per-link value {column!r} (has: {names})")
        rows = (self.page.evaluate(READ_LINK_COLUMNS_JS, [{"name": meta["name"], "columns": meta["columns"]}])
                .get(meta["name"]) or [])
        norm = lambda t: re.sub(r"\s+", " ", str(t or "")).strip().lower()
        hit = next((i for i, r in enumerate(rows) if norm(r["name"]) == norm(record)), None)
        if hit is None:
            linked = ", ".join(repr(r["name"]) for r in rows) or "nothing"
            return self._result(False, f"{record!r} is not linked in {meta['label']} yet (linked: {linked}); "
                                       "link it first")
        item = cell.locator(".link-container .list-group-item").nth(hit)
        if col["type"] == "bool":
            want = bool(value)
            if rows[hit].get(column) is None:
                return self._result(False, f"{col['label']} can't be changed on this form")
            if rows[hit][column] != want:
                item.locator(".dropdown-toggle").first.click()
                toggle = item.locator(f'[data-action="toggleBoolColumn"][data-column="{column}"]')
                toggle.wait_for(state="visible", timeout=3000)
                toggle.click()
            shown = want
        else:
            box = item.locator(f'input[data-column="{column}"]')
            if not box.count():
                return self._result(False, f"{col['label']} can't be typed on this form")
            text = str(value if value is not None else "")
            if col.get("max_length") and len(text) > col["max_length"]:
                return self._result(False, f"{col['label']} is at most {col['max_length']} characters")
            box.fill(text)
            box.dispatch_event("change")
            box.blur()
            shown = text
        after = (self.page.evaluate(READ_LINK_COLUMNS_JS, [{"name": meta["name"], "columns": meta["columns"]}])
                 .get(meta["name"]) or [])
        got = after[hit].get(column) if hit < len(after) else None
        name = rows[hit]["name"]
        if got != shown:
            return self._result(False, f"{col['label']} at {name} reads back {got!r}, expected {shown!r}")
        what = (f"{col['label']} at {name}: {'on' if shown else 'off'}" if col["type"] == "bool"
                else f"{col['label']} at {name}: {shown!r}")
        return self._result(True, "Set " + what)

    @_safe
    def add_entry(self, record_type: str, field: str, value: str, phone_type: str | None = None,
                  primary: bool = False) -> Result:
        """Add another email address / phone number with the field's "+" button."""
        meta, cell, reason = self._multi_field(record_type, field)
        if reason:
            return self._result(False, reason)
        if phone_type and meta["type"] != "phone":
            return self._result(False, f"{meta['label']} has no type to choose")
        inputs = cell.locator(self._entry_selector(meta))
        n = inputs.count()
        if n == 1 and not inputs.first.input_value():
            index = 0                                  # the first entry is still empty: use it
        else:
            action = "addEmailAddress" if meta["type"] == "email" else "addPhoneNumber"
            add = cell.locator(f'button[data-action="{action}"]')
            if add.is_disabled():
                return self._result(False, f"Fill the current {meta['label']} entry before adding another")
            add.click()
            for _ in range(50):
                if inputs.count() > n:
                    break
                self.page.wait_for_timeout(100)
            index = n
        target = inputs.nth(index)
        target.fill(str(value))
        target.dispatch_event("change")
        target.blur()
        if target.input_value() != str(value):
            return self._result(False, f"Entry {index + 1} reads back {target.input_value()!r}")
        did = [f"Added {meta['label']} entry {index + 1}: {value!r}"]
        ok = True
        if phone_type:
            t_ok, t_did = self._set_phone_type(meta, self._entry_block(cell, meta, index), phone_type)
            ok, did = ok and t_ok, did + [t_did]
        if primary:
            p_ok, p_did = self._set_primary(meta, cell, index)
            ok, did = ok and p_ok, did + [p_did]
        return self._result(ok, "; ".join(did))

    @_safe
    def set_entry(self, record_type: str, field: str, entry: int, phone_type: str | None = None,
                  primary: bool = False) -> Result:
        """Change the phone type of an existing entry and/or make it the primary one."""
        meta, cell, reason = self._multi_field(record_type, field)
        if reason:
            return self._result(False, reason)
        count = cell.locator(self._entry_selector(meta)).count()
        index = int(entry) - 1
        if not 0 <= index < count:
            return self._result(False, f"{meta['label']} has {count} entr{'y' if count == 1 else 'ies'}; "
                                       f"there is no entry {entry}")
        if not phone_type and not primary:
            return self._result(False, "Nothing to change: give a phone type or primary")
        if phone_type and meta["type"] != "phone":
            return self._result(False, f"{meta['label']} has no type to choose")
        ok, did = True, []
        if phone_type:
            t_ok, t_did = self._set_phone_type(meta, self._entry_block(cell, meta, index), phone_type)
            ok, did = ok and t_ok, did + [t_did]
        if primary:
            p_ok, p_did = self._set_primary(meta, cell, index)
            ok, did = ok and p_ok, did + [p_did]
        return self._result(ok, f"{meta['label']} entry {entry}: " + "; ".join(did))

    @_safe
    def clear_field(self, record_type: str, field: str) -> Result:
        meta, cell, reason = self._resolve_field(record_type, field)
        if reason:
            return self._result(False, reason)
        name, ftype = meta["name"], meta["type"]
        if ftype in TEXT_TYPES:
            ok, did = self._fill_text(cell, meta, "")
            did = f"Cleared {name}" if ok else did
        elif ftype == "date":
            actual = self._type_date(cell, meta, "")
            ok, did = actual == "", (f"Cleared {name}" if actual == "" else f"{name} still reads {actual!r}")
        elif ftype == "enum":
            select = cell.locator(f'select[data-name="{name}"]').first
            if "selectized" in (select.get_attribute("class") or ""):
                control = cell.locator(f'select[data-name="{name}"] + .selectize-control')
                empty = next((o for o in self._selectize_options(control)
                              if o.get_attribute("data-value") == ""), None)
                if empty is None:
                    control.locator(".selectize-input input").press("Tab")
                    return self._result(False, f"{meta['label']} has no empty option; it cannot be cleared")
                empty.click()
            else:
                select.select_option(value="")
            ok = select.input_value() == ""
            did = f"Cleared {name}" if ok else f"{name} still reads {select.input_value()!r}"
        elif ftype == "linkMultiple":
            removers = cell.locator('.link-container [data-action="clearLink"]')
            while removers.count():
                removers.first.click()
            ok = not self._linked_names(cell, meta)
            did = f"Removed all links from {name}" if ok else f"{name} still links {self._linked_names(cell, meta)}"
        elif ftype == "link":
            btn = cell.locator('button[data-action="clearLink"]')
            if btn.count():
                btn.first.click()
            ok = not self._linked_names(cell, meta)
            did = f"Cleared {name}" if ok else f"{name} still reads {self._linked_names(cell, meta)}"
        else:
            ok, did = False, f"{meta['label']} is a {ftype} field, which clear_field does not support yet"
        return self._result(ok, did)

    @_safe
    def read_screen(self) -> Result:
        return self._result(True, "Read the screen")

    # ---- visitor input (the visitor's turn) -----------------------------

    def _visitor_guard(self, on: bool, allowed_ids: list[str]) -> None:
        self.page.evaluate(GUARD_JS)
        self.page.evaluate("([v, a]) => window.__cedricGuard.set(v, a)", [on, list(allowed_ids)])

    def visitor_mode(self, on: bool, allowed_ids: list[str] | None = None) -> Result:
        """Start or end the visitor's turn. While on, the page guard blocks
        disabled actions on real input events. When the turn ends, dialog state
        the visitor may have changed is dropped if no dialog is open any more."""
        page = self.page
        if not page or page.is_closed():
            return {"ok": False, "did": "browser is not open"}
        try:
            self._visitor_guard(on, allowed_ids or [])
            self._close_popups()
            if not on and not page.locator(".modal-dialog:visible").count():
                self._dialog = self._quick = None
            return self._result(True, "Visitor's turn" if on else "Cedric's turn")
        except PlaywrightError as exc:
            return {"ok": False, "did": f"visitor_mode failed: {str(exc).splitlines()[0]}"}

    def _close_popups(self) -> None:
        for p in list(self._context.pages if self._context else []):
            if p is not self.page:
                try:
                    p.close()
                except PlaywrightError:
                    pass

    def visitor_input(self, ev: dict, allowed_ids: list[str]) -> dict:
        """Perform one validated visitor event (see visitor.validate_event).

        Returns {ok, did, blocked, message}: blocked is None or 'disabled' /
        'not_yours'. Cheap on purpose (no screen read): the caller reads the
        screen once the visitor pauses.
        """
        page = self.page
        if not page or page.is_closed():
            return {"ok": False, "did": "browser is not open", "blocked": None, "message": None}
        out = {"ok": True, "did": "", "blocked": None, "message": None}
        try:
            self._visitor_guard(True, allowed_ids)
            page.evaluate("() => window.__cedricGuard.takeBlocked()")
            before = page.evaluate("() => location.hash")
            kind = ev["type"]
            if kind == "click":
                x, y = ev["x"], ev["y"]
                reason = page.evaluate("([x, y]) => window.__cedricGuard.checkPoint(x, y)", [x, y])
                if reason:
                    out.update(ok=False, blocked=reason, did="blocked click")
                else:
                    target = page.evaluate("([x, y]) => window.__cedricGuard.describePoint(x, y)", [x, y])
                    page.mouse.click(x, y)
                    out["did"] = "click" + (f" on {target['label']!r}" if target and target.get("label") else "")
                    out["target"] = target
            elif kind == "scroll":
                page.mouse.move(ev["x"], ev["y"])
                page.mouse.wheel(ev["dx"], ev["dy"])
                out["did"] = "scroll"
            elif kind == "key":
                reason = page.evaluate("([k, m]) => window.__cedricGuard.checkKey(k, m)",
                                       [ev["key"], ev.get("modifiers") or []])
                if reason:
                    out.update(ok=False, blocked=reason, did="blocked key")
                else:
                    how, what = visitor_key(ev)
                    page.keyboard.type(what) if how == "type" else page.keyboard.press(what)
                    out["did"] = "key"
            else:
                return {"ok": False, "did": "unknown event", "blocked": None, "message": None}
            if not out["blocked"]:
                if kind == "click":
                    page.wait_for_timeout(120)
                caught = page.evaluate("() => window.__cedricGuard.takeBlocked()")
                if caught:
                    out.update(ok=False, blocked=caught["reason"], did=f"blocked {kind}")
                route = page.evaluate("() => window.__cedricGuard.blockedRoute()")
                if route:
                    page.evaluate("(h) => { location.hash = h; }", before or "#")
                    out.update(ok=False, blocked="disabled", did=f"blocked page {route}")
            self._close_popups()
            if self._blocked:            # domain lock (route handler)
                out.update(ok=False, blocked="disabled", did="blocked navigation outside the demo")
                self._blocked.clear()
        except (PlaywrightError, PlaywrightTimeout) as exc:
            out.update(ok=False, did=f"input failed: {str(exc).splitlines()[0] if str(exc) else type(exc).__name__}")
        if out["blocked"]:
            out["message"] = VISITOR_MESSAGES.get(out["blocked"], VISITOR_MESSAGES["disabled"])
        return out

    # ---- select / create dialogs ------------------------------------------

    def _click_dialog_cancel(self) -> None:
        m = self._top_modal()
        cancel = m.locator('.modal-footer button[data-name="cancel"]:visible')
        if cancel.count():
            cancel.first.click()
        else:
            m.locator('.modal-header .close:visible, .modal-header [data-action="close"]:visible').first.click()

    def _dialog_rows(self) -> list[str]:
        """Names of the visible rows in the topmost dialog (one JS call, so a
        list re-rendering underneath can't leave stale element handles)."""
        return self.page.evaluate("""() => {
            const vis = e => !!(e && (e.offsetWidth || e.offsetHeight));
            const ms = [...document.querySelectorAll('.modal-dialog')].filter(vis);
            if (!ms.length) return [];
            return [...ms[ms.length - 1].querySelectorAll('tr.list-row')].filter(vis).map(r => {
                const td = r.querySelector('td[data-name="name"]') || r;
                return (td.innerText || '').replace(/\\u00a0/g, ' ').trim();
            });
        }""")

    def _dialog_row(self, index: int):
        return self._top_modal().locator("tr.list-row:visible").nth(index)

    def _wait_dialog_list(self) -> bool:
        return self._wait("""() => {
            const ms = [...document.querySelectorAll('.modal-dialog')].filter(e => e.offsetWidth || e.offsetHeight);
            if (!ms.length) return false;
            const m = ms[ms.length - 1];
            return !!m.querySelector('tr.list-row') || /no data/i.test(m.innerText);
        }""", timeout=15000)

    def _open_select(self) -> bool:
        return bool(self._dialog) and self.page.locator(
            ".modal-dialog:visible input[data-name='textFilter'], .modal-dialog:visible tr.list-row").count() > 0

    @_safe
    def open_link_dialog(self, record_type: str, field: str) -> Result:
        """Open a link field's "Select · <Type>" dialog (its arrow button)."""
        meta, cell, reason = self._resolve_field(record_type, field)
        if reason:
            return self._result(False, reason)
        if meta["type"] not in LINK_TYPES:
            return self._result(False, f"{meta['label']} is not a link field")
        button = cell.locator('button[data-action="selectLink"]:visible')
        if not button.count():
            return self._result(False, f"{meta['label']} has no select button here")
        button.first.click()
        ok = self._wait_dialog_list()
        if ok:
            self._dialog = {"field": meta["name"], "target": meta.get("link_to"),
                            "multiple": meta["type"] == "linkMultiple", "parent_type": record_type}
        return self._result(ok, f"Opened the list to choose {meta['label']}" if ok
                            else f"The {meta['label']} list did not open")

    @_safe
    def dialog_search(self, text: str) -> Result:
        if not self._open_select():
            return self._result(False, "No select dialog is open")
        before = self._dialog_rows()
        box = self._top_modal().locator('input[data-name="textFilter"]').first
        box.fill(str(text))
        box.press("Enter")
        for _ in range(60):                        # wait for the list to change
            self.page.wait_for_timeout(100)
            now = self._dialog_rows()
            if now != before or (not now and "no data" in self._top_modal().inner_text().lower()):
                break
        self.page.wait_for_timeout(200)
        return self._result(True, f"Searched the list for {text!r}")

    @_safe
    def dialog_show_more(self) -> Result:
        if not self._open_select():
            return self._result(False, "No select dialog is open")
        more = self._top_modal().locator('[data-action="showMore"]:visible')
        if not more.count():
            return self._result(False, "There are no more rows to show")
        n = len(self._dialog_rows())
        more.first.click()
        for _ in range(60):
            self.page.wait_for_timeout(100)
            if len(self._dialog_rows()) > n:
                break
        return self._result(True, "Showed more rows")

    @_safe
    def dialog_choose(self, names: list[str]) -> Result:
        """Choose rows by exact (case-insensitive) name, then Select (or, for a
        single-choice list, click the name). Never picks a near match."""
        if not self._open_select():
            return self._result(False, "No select dialog is open")
        names = [str(n).strip() for n in (names or []) if str(n).strip()]
        if not names:
            return self._result(False, "No names given")
        rows = self._dialog_rows()
        by_name: dict[str, list[tuple[str, int]]] = {}
        for i, text in enumerate(rows):
            by_name.setdefault(text.casefold(), []).append((text, i))
        missing = [n for n in names if n.casefold() not in by_name]
        dup = [n for n in names if len(by_name.get(n.casefold(), [])) > 1]
        if missing or dup:
            shown = "; ".join(rows[:10]) or "none"
            why = (f"not in the visible list: {', '.join(missing)}" if missing
                   else f"several rows are named {', '.join(dup)}")
            return self._result(False, f"Nothing chosen: {why}. Visible: {shown}")
        dialog = self._dialog or {}
        multiple = self._top_modal().locator("tr.list-row input.record-checkbox").count() > 0
        if not multiple and len(names) > 1:
            return self._result(False, "This list takes only one choice")
        chosen = [by_name[n.casefold()][0] for n in names]
        if multiple:
            for _, i in chosen:
                self._dialog_row(i).locator("input.record-checkbox").check()
            self._top_modal().locator('.modal-footer button[data-name="select"]').first.click()
        else:
            self._dialog_row(chosen[0][1]).locator('td[data-name="name"] a').first.click()
        for _ in range(50):
            if not self._open_select():
                break
            self.page.wait_for_timeout(100)
        self._dialog = None
        field = dialog.get("field")
        linked: list[str] = []
        if field:
            cell = self._form_root().locator(f'.cell[data-name="{field}"]')
            if cell.count():
                if dialog.get("multiple"):
                    linked = self._cell_linked(cell.first)
                else:
                    v = cell.locator("input.main-element").first
                    linked = [v.input_value().strip()] if v.count() else []
        labels = [t for t, _ in chosen]
        ok = all(t in linked for t in labels) if field else True
        return self._result(ok, f"Selected {', '.join(labels)}" if ok
                            else f"Chose {', '.join(labels)} but the field shows {linked}")

    @_safe
    def dialog_close(self) -> Result:
        """Close the topmost dialog with its Cancel (or ×) button, never Escape."""
        if not self.page.locator(".modal-dialog:visible").count():
            return self._result(False, "No dialog is open")
        if self._quick and self._quick_open():
            return self.cancel_form()
        self._click_dialog_cancel()
        self.page.wait_for_timeout(400)
        self._dialog = None
        return self._result(True, "Closed the dialog")

    @_safe
    def dialog_create(self) -> Result:
        """Click "+ Create" in the open select dialog: a create form opens on top."""
        if not self._open_select():
            return self._result(False, "No select dialog is open")
        button = self._top_modal().locator('.modal-footer button[data-name="create"]:visible')
        if not button.count():
            return self._result(False, "This list has no Create button")
        button.first.click()
        ok = self._wait("""() => {
            const ms = [...document.querySelectorAll('.modal-dialog')].filter(e => e.offsetWidth || e.offsetHeight);
            return ms.length > 0 && !!ms[ms.length - 1].querySelector('.record input[data-name]');
        }""", timeout=15000)
        if ok:
            d = self._dialog or {}
            self._quick = {"type": d.get("target"), "field": d.get("field"), "parent_type": d.get("parent_type")}
        return self._result(ok, f"Opened a new {(self._dialog or {}).get('target') or 'record'} form in a dialog"
                            if ok else "The create form did not open")

    @_safe
    def verify_created(self, record_type: str, record_id: str, expected: dict, parent_field: str | None) -> Result:
        """A record created from a dialog: check its API data, and that the
        field that opened the dialog now shows it."""
        if not valid_record_type(record_type) or not re.fullmatch(r"[A-Za-z0-9]+", record_id or ""):
            return self._result(False, "Refused: invalid record type or id")
        api = self.api_get(f"api/v1/{record_type}/{record_id}")
        checks, failed = [], False
        body = api.get("body") if isinstance(api.get("body"), dict) else None
        if api.get("status") != 200 or body is None:
            failed = True
            checks.append(f"FAIL api: GET /api/v1/{record_type}/{record_id} -> HTTP {api.get('status')}")
        else:
            bad = [f"{k}: expected {v!r}, got {body.get(k)!r}" for k, v in expected.items()
                   if not values_match(k, body.get(k), v)]
            failed |= bool(bad)
            checks.append("FAIL api: " + "; ".join(bad) if bad else f"api ok ({len(expected)} fields match)")
        if parent_field and body is not None:
            cell = self.page.locator(f'#main .record .cell[data-name="{parent_field}"]')
            linked = self._cell_linked(cell.first) if cell.count() else []
            if not linked and cell.count():
                v = cell.locator("input.main-element")
                linked = [v.first.input_value().strip()] if v.count() else []
            name = str(body.get("name") or "").strip()
            if name and name in linked:
                checks.append(f"linked to {parent_field}")
            else:
                failed = True
                checks.append(f"FAIL link: {parent_field} shows {linked}, not {name!r}")
        return self._result(not failed, f"Verified {record_type} {record_id}: " + "; ".join(checks))

    @_safe
    def cancel_form(self) -> Result:
        """Leave the current create/edit form without saving, confirming any
        "leave the form?" dialog. Never clicks Save."""
        route = self._route()
        page = self.page
        if self._quick:
            # Leave the create dialog and everything stacked with it (a duplicate
            # warning on top, the select list below) with Cancel, never Escape.
            for _ in range(6):
                if not page.locator(".modal-dialog:visible").count():
                    break
                if page.locator(CONFIRM_DIALOG).count():
                    page.locator(CONFIRM_DIALOG).first.click()
                else:
                    self._click_dialog_cancel()
                page.wait_for_timeout(400)
            if page.locator(".modal-dialog:visible").count():
                return self._result(False, "Clicked Cancel but a dialog is still open")
            self._quick, self._dialog = None, None
            return self._result(True, "Closed the create dialog without saving (nothing was created)")
        if self._form() is None:
            return self._result(False, f"Not on a create/edit form (current page: #{route})")
        # Close any other dialog in the way (e.g. the duplicate warning) with its Cancel.
        other = page.locator('.modal:not(.dialog-confirm) .modal-dialog:visible button[data-name="cancel"]')
        while other.count():
            other.first.click()
            page.wait_for_timeout(300)

        # "cancel" on a create form, "cancelEdit" when editing a record in place
        page.locator('#main .record button[data-action="cancel"]:visible, '
                     '#main .record button[data-action="cancelEdit"]:visible').first.click()
        confirmed = False
        for _ in range(100):
            confirm = page.locator(CONFIRM_DIALOG)
            if confirm.count():
                confirm.first.click()
                confirmed = True
            if self._form() is None:
                break
            page.wait_for_timeout(100)
        new_route = self._route()
        if self._form() is not None:
            return self._result(False, "Clicked Cancel but the form is still open")
        self._wait(f"() => location.hash === '#{new_route}' && !!document.querySelector('#main .page-header')",
                   timeout=10000)
        did = f"Left the form without saving (now on #{new_route})"
        if confirmed:
            did += "; confirmed the 'leave the form?' dialog"
        return self._result(True, did)

    @_safe
    def save_record(self, confirm_duplicate: bool = False) -> Result:
        page = self.page
        dup_open = bool(page and page.evaluate(DUPLICATE_DIALOG_JS))
        quick = self._quick if (self._quick and (dup_open or self._quick_open())) else None
        form = self._form()
        if quick:
            record_type = quick["type"]
        elif form:
            record_type = form["record_type"]
        else:
            return self._result(False, "Not on a create/edit form")

        if dup_open and not confirm_duplicate:
            return self._result(False, "A possible-duplicate dialog is open; call "
                                       "save_record(confirm_duplicate=True) to create anyway")
        if dup_open:
            button = self._top_modal().locator('button[data-name="save"]:visible').first
        elif quick:
            button = self._top_modal().locator('.modal-footer button[data-name="save"]:visible').first
        else:
            button = page.locator('#main .record button[data-action="save"]:visible').first

        api_path = f"/api/v1/{record_type}"

        def is_save_request(req) -> bool:
            path = urlparse(req.url).path.rstrip("/")
            return req.method in ("POST", "PUT", "PATCH") and (
                path == api_path or path.startswith(api_path + "/"))

        # Race: either a save request goes out, or client-side validation marks
        # a cell .has-error (its "X is required" popover only lasts a few seconds,
        # so read the screen as soon as that happens).
        sent: list = []
        listener = lambda req: sent.append(req) if is_save_request(req) else None
        page.on("request", listener)
        try:
            button.click()
            waited = 0
            while not sent and waited < 5000:
                if page.evaluate("() => !!document.querySelector('#main .cell.has-error, .modal-dialog .cell.has-error')"):
                    return self._result(False, "Save was blocked by form validation")
                page.wait_for_timeout(100)
                waited += 100
        finally:
            page.remove_listener("request", listener)
        if not sent:
            return self._result(False, "Clicked Save but no save request was sent")

        response = sent[0].response()
        status = response.status if response else 0

        if status == 409:
            if confirm_duplicate:
                return self._result(False, "Server still reports a duplicate (409)")
            self._wait(DUPLICATE_DIALOG_JS, timeout=5000)
            return self._result(False, "EspoCRM thinks this record might already exist; "
                                       "call save_record(confirm_duplicate=True) to create anyway")
        if not (200 <= status < 300):
            page.wait_for_timeout(500)
            return self._result(False, f"Server rejected the save (HTTP {status})")

        record_id = (response.json() or {}).get("id", "")
        if quick:
            # The create dialog closes and EspoCRM links the new record to the
            # field that opened it; the select dialog closes with it.
            for _ in range(int(self.timeout / 100)):
                if not self._quick_open() and not page.evaluate(DUPLICATE_DIALOG_JS):
                    break
                page.wait_for_timeout(100)
            for _ in range(30):
                if not page.locator(".modal-dialog:visible").count():
                    break
                page.wait_for_timeout(100)
            self._quick, self._dialog = None, None
            result = self._result(True, f"Saved {record_type} {record_id} from the dialog")
            result["saved_id"] = record_id
            return result
        view_route = f"{record_type}/view/{record_id}"
        ok = self._wait(DETAIL_READY_JS, view_route)
        return self._result(ok, f"Saved {record_type} {record_id}" if ok
                            else f"Server saved {record_type} {record_id} but the detail view did not load")

    @_safe
    def verify_record(self, expected: dict) -> Result:
        checks: list[str] = []
        failed = False

        # 1. URL is #<Type>/view/<id>
        route = self._route()
        m = VIEW_ROUTE_RE.match(route)
        if not m:
            return self._result(False, f"FAIL url: expected #<Type>/view/<id>, got #{route}")
        record_type, record_id = m.groups()
        self._wait(DETAIL_READY_JS, route)
        checks.append(f"url ok (#{route})")

        # 2. The page shows the expected name
        name = expected_display_name(expected)
        header = self.page.locator("#main .page-header .header-title").first.inner_text()
        name_cell = self.page.locator('#main .record .cell[data-name="name"] .field')
        shown = name_cell.first.inner_text() if name_cell.count() else ""
        norm = lambda s: re.sub(r"\s+", " ", s).strip()
        if not name:
            failed = True
            checks.append("FAIL name: expected dict has no name/firstName/lastName")
        elif name in norm(header) and (not shown or name in norm(shown)):
            checks.append(f"name shown ok ({name!r})")
        else:
            failed = True
            checks.append(f"FAIL name: expected {name!r}, header {norm(header)!r}, field {norm(shown)!r}")

        # 3. API returns the expected values (fetch inside the page = same session)
        api = self.api_get(f"api/v1/{record_type}/{record_id}")
        if api["status"] != 200 or not isinstance(api["body"], dict):
            failed = True
            checks.append(f"FAIL api: GET /api/v1/{record_type}/{record_id} -> HTTP {api['status']}")
        else:
            body = api["body"]
            mismatches = [
                f"{k}: expected {v!r}, got {body.get(k)!r}"
                for k, v in expected.items()
                if not k.endswith("Columns") and not values_match(k, body.get(k), v)
            ]
            for k, v in expected.items():
                if k.endswith("Columns") and isinstance(v, dict):
                    base = k[:-len("Columns")]
                    mismatches += link_columns_match(body.get(k), body.get(f"{base}Names"), v)
            if mismatches:
                failed = True
                checks.append("FAIL api: " + "; ".join(mismatches))
            else:
                checks.append(f"api ok ({len(expected)}/{len(expected)} fields match)")

        return self._result(not failed, f"Verified {record_type} {record_id}: " + "; ".join(checks))


# --------------------------------------------------------------------------
# Module-level API backed by one shared browser session
# --------------------------------------------------------------------------

_session: EspoBrowser | None = None


def session() -> EspoBrowser:
    global _session
    if _session is None:
        _session = EspoBrowser()
    return _session


def open_demo() -> Result:
    return session().open_demo()


def open_page(page: str, discard: bool = False) -> Result:
    return session().open_page(page, discard)


def start_create(record_type: str, discard: bool = False) -> Result:
    return session().start_create(record_type, discard)


def fill_field(record_type: str, field: str, value: Any, phone_type: str | None = None) -> Result:
    return session().fill_field(record_type, field, value, phone_type)


def set_link_column(record_type: str, field: str, record: str, column: str, value: Any) -> Result:
    return session().set_link_column(record_type, field, record, column, value)


def add_entry(record_type: str, field: str, value: str, phone_type: str | None = None,
              primary: bool = False) -> Result:
    return session().add_entry(record_type, field, value, phone_type, primary)


def set_entry(record_type: str, field: str, entry: int, phone_type: str | None = None,
              primary: bool = False) -> Result:
    return session().set_entry(record_type, field, entry, phone_type, primary)


def start_edit(record_type: str, record_id: str, discard: bool = False) -> Result:
    return session().start_edit(record_type, record_id, discard)


def reload_page(discard: bool = False) -> Result:
    return session().reload_page(discard)


def clear_field(record_type: str, field: str) -> Result:
    return session().clear_field(record_type, field)


def cancel_form() -> Result:
    return session().cancel_form()


def read_screen() -> Result:
    return session().read_screen()


def save_record(confirm_duplicate: bool = False) -> Result:
    return session().save_record(confirm_duplicate=confirm_duplicate)


def verify_record(expected: dict) -> Result:
    return session().verify_record(expected)


def close() -> None:
    global _session
    if _session is not None:
        _session.close()
        _session = None


def start_screencast(on_frame, quality: int = 70) -> bool:
    return session().start_screencast(on_frame, quality)


def stop_screencast() -> None:
    session().stop_screencast()


def open_link_dialog(record_type: str, field: str) -> Result:
    return session().open_link_dialog(record_type, field)


def dialog_search(text: str) -> Result:
    return session().dialog_search(text)


def dialog_show_more() -> Result:
    return session().dialog_show_more()


def dialog_choose(names: list[str]) -> Result:
    return session().dialog_choose(names)


def dialog_close() -> Result:
    return session().dialog_close()


def dialog_create() -> Result:
    return session().dialog_create()


def verify_created(record_type: str, record_id: str, expected: dict, parent_field: str | None) -> Result:
    return session().verify_created(record_type, record_id, expected, parent_field)


def visitor_mode(on: bool, allowed_ids: list[str] | None = None) -> Result:
    return session().visitor_mode(on, allowed_ids)


def visitor_input(ev: dict, allowed_ids: list[str]) -> dict:
    return session().visitor_input(ev, allowed_ids)
