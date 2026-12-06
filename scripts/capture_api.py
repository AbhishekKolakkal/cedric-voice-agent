"""Capture EspoCRM API structure (read-only GETs) into raw/*.json.

Usage: .venv/bin/python scripts/capture_api.py [--headless]

Uses espo.open_demo() for a logged-in session, then calls the API with fetch()
from inside the page so the session cookie is used. Only GET requests are made.
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.browser import espo  # noqa: E402
from app.knowledge.menu import flatten_tab_list  # noqa: E402

RAW = ROOT / "raw"
LOGS = ROOT / "logs"

GET_JS = """
async (path) => {
  const r = await fetch(path, {method: 'GET', headers: {'Accept': 'application/json'}, credentials: 'same-origin'});
  const text = await r.text();
  let body = null;
  try { body = JSON.parse(text); } catch (e) { body = null; }
  return {status: r.status, body, text: body === null ? text.slice(0, 300) : null};
}
"""

log = logging.getLogger("capture_api")


def api_get(page, path: str) -> dict:
    if not path.startswith("api/v1/"):
        raise ValueError(path)
    return page.evaluate(GET_JS, path)


def save(name: str, data) -> Path:
    path = RAW / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def main() -> int:
    RAW.mkdir(exist_ok=True)
    LOGS.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(LOGS / "capture_api.log")],
    )
    sess = espo.session()
    if "--headless" in sys.argv:
        sess.headless = True

    try:
        res = espo.open_demo()
        if not res["ok"]:
            log.error("open_demo failed: %s", res)
            return 1
        page = sess.page

        core = {}
        for name in ("Settings", "Metadata", "I18n"):
            r = api_get(page, f"api/v1/{name}")
            if r["status"] != 200 or r["body"] is None:
                log.error("GET %s -> HTTP %s %s", name, r["status"], r["text"])
                return 1
            core[name] = r["body"]
            log.info("GET %s -> 200, saved %s", name, save(f"{name}.json", r["body"]).name)

        # Permissions and the Home dashboard come with the logged-in user. Keep only
        # those: never the session token, the user record or other preferences.
        r = api_get(page, "api/v1/App/user")
        if r["status"] == 200 and r["body"]:
            b = r["body"]
            prefs = b.get("preferences") or {}
            options = prefs.get("dashletsOptions") or {}
            app_user = {
                "acl_table": (b.get("acl") or {}).get("table", {}),
                "dashboard": [
                    {"name": tab.get("name"),
                     "panels": [{"id": d.get("id"), "type": d.get("name"),
                                 "title": (options.get(d.get("id")) or {}).get("title")}
                                for d in tab.get("layout") or []]}
                    for tab in prefs.get("dashboardLayout") or []
                ],
            }
            log.info("GET App/user -> 200, saved %s (acl table + dashboard only)", save("AppUser.json", app_user).name)
        else:
            log.warning("App/user -> HTTP %s; permissions and dashboard not captured", r["status"])

        menu = flatten_tab_list(core["Settings"].get("tabList", []))
        entity_defs = core["Metadata"].get("entityDefs", {})
        ok, failed = 0, []
        for item in menu:
            t = item["type"]
            if t not in entity_defs:
                log.info("skip layout for %s (not a record type)", t)
                continue
            r = api_get(page, f"api/v1/{t}/layout/detail")
            if r["status"] != 200 or r["body"] is None:
                log.warning("layout %s -> HTTP %s %s", t, r["status"], r["text"])
                failed.append(t)
                continue
            save(f"layouts/{t}.detail.json", r["body"])
            ok += 1
            # The side panel (Assigned User, Teams, ...) is a separate layout.
            side = api_get(page, f"api/v1/{t}/layout/defaultSidePanel")
            if side["status"] == 200 and isinstance(side["body"], list):
                save(f"layouts/{t}.side.json", side["body"])
            else:
                log.info("no side-panel layout for %s (HTTP %s)", t, side["status"])
        log.info("menu items: %d, layouts saved: %d, failed: %s", len(menu), ok, failed or "none")
    finally:
        espo.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
