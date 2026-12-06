"""Fill every Contact form field, read it back, then cancel WITHOUT saving.

Usage: .venv/bin/python scripts/try_fill_all.py [--headless]

Steps: open the create form; fill every field from the software map (incl.
salutation, birthday, full address, accounts with a real account name looked
up via GET /api/v1/Account?maxSize=5); clear + refill one field; try bad
values; print read_screen(); cancel. Then checks that no write request was
sent and that no contact with the test last name exists.
Exits 0 only if every check passed.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.browser import espo  # noqa: E402
from app.browser.values import iso_to_site_date  # noqa: E402

RECORD = "Contact"
failures: list[str] = []


def show(label: str, result: dict, full: bool = False) -> dict:
    print(f"--- {label} ---")
    if full:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        brief = {"ok": result["ok"], "did": result["did"], "page": result["screen"]["page"]}
        if result["screen"]["errors"]:
            brief["errors"] = result["screen"]["errors"]
        print(json.dumps(brief, ensure_ascii=False))
    return result


def expect(cond: bool, what: str) -> None:
    if not cond:
        failures.append(what)
        print(f"   !! CHECK FAILED: {what}")


def ambiguous_prefix(sess, exclude: list[str]) -> str | None:
    """A 2-letter prefix that at least 2 existing account names start with."""
    body = sess.api_get("api/v1/Account?maxSize=200&select=name&orderBy=name")["body"] or {}
    names = [a["name"] for a in body.get("list", []) if a["name"] not in exclude]
    counts: dict[str, int] = {}
    for n in names:
        if len(n) >= 2 and n[:2].isalpha():
            counts[n[:2].lower()] = counts.get(n[:2].lower(), 0) + 1
    best = max(counts.items(), key=lambda kv: kv[1], default=(None, 0))
    return best[0] if best[1] >= 2 else None


def main() -> int:
    sess = espo.session()
    if "--headless" in sys.argv:
        sess.headless = True
    date_fmt = sess.knowledge.site_settings()["dateFormat"]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    last_name = f"CedricTest Fill {stamp}"   # all test contacts start with CedricTest
    writes: list[str] = []

    try:
        r = show("open_demo", espo.open_demo())
        if not r["ok"]:
            return 1
        sess.page.on("request", lambda req: writes.append(f"{req.method} {urlparse(req.url).path}")
                     if req.method != "GET" and "/api/v1/" in req.url else None)

        accounts = sess.api_get("api/v1/Account?maxSize=5&select=name")
        account_names = [a["name"] for a in (accounts["body"] or {}).get("list", [])]
        print(f"--- existing accounts (GET /api/v1/Account?maxSize=5) --- {account_names}")
        expect(accounts["status"] == 200 and account_names, "could not list accounts")

        expect(show("start_create", espo.start_create(RECORD))["ok"], "start_create")

        # value to fill -> value expected on screen
        plan = {
            "salutationName": ("doctor", "Dr."),
            "firstName": ("Test", "Test"),
            "lastName": (last_name, last_name),
            "emailAddress": (f"fill.{stamp}@example.com", f"fill.{stamp}@example.com"),
            "phoneNumber": ("+1 555 010 1234", "+1 555 010 1234"),
            "addressStreet": ("221 Test Street", "221 Test Street"),
            "addressCity": ("Springfield", "Springfield"),
            "addressState": ("Oregon", "Oregon"),
            "addressCountry": ("United States", "United States"),
            "addressPostalCode": ("97477", "97477"),
            "birthday": ("1992-03-14", iso_to_site_date("1992-03-14", date_fmt)),
            "description": ("Filled by try_fill_all.py, never saved.", "Filled by try_fill_all.py, never saved."),
            # side panel (the demo has one user and the teams Sales and Support)
            "assignedUser": ("Jack Adams", "Jack Adams"),
            "teams": ("Sales", ["Sales"]),
        }
        read_only = {f["name"] for f in sess.knowledge.get_fields(RECORD) if f.get("read_only")}
        map_fields = [f["name"] for f in sess.knowledge.get_fields(RECORD) if f["name"] not in read_only]
        missing = [f for f in map_fields if f not in plan and f != "accounts"]
        expect(not missing, f"no test value for map fields {missing}")

        expected_screen: dict = {}
        for name in map_fields:
            if name == "accounts":
                linked = None
                for acct in account_names:   # first one that resolves to a single account
                    r = show(f"fill_field accounts {acct!r}", espo.fill_field(RECORD, "accounts", acct))
                    if r["ok"]:
                        linked = acct
                        break
                expect(linked is not None, "could not link any of the listed accounts")
                expected_screen["accounts"] = [linked] if linked else []
                continue
            value, shown = plan[name]
            r = show(f"fill_field {name} {value!r}", espo.fill_field(RECORD, name, value))
            expect(r["ok"], f"fill {name}")
            expected_screen[name] = shown

        # clear one field and refill it with a different value
        r = show("clear_field birthday", espo.clear_field(RECORD, "birthday"))
        expect(r["ok"] and r["screen"]["values"].get("birthday") == "", "clear birthday")
        r = show("fill_field birthday '1985-12-24'", espo.fill_field(RECORD, "birthday", "1985-12-24"))
        expect(r["ok"], "refill birthday")
        expected_screen["birthday"] = iso_to_site_date("1985-12-24", date_fmt)

        # bad values must fail cleanly and change nothing
        r = show("fill_field salutationName 'Professor' (expected to fail)",
                 espo.fill_field(RECORD, "salutationName", "Professor"), full=True)
        expect(not r["ok"] and "Allowed options" in r["did"], "bad salutation should fail with options")
        r = show("fill_field accounts 'zzq no such account' (expected to fail)",
                 espo.fill_field(RECORD, "accounts", "zzq no such account"))
        expect(not r["ok"], "unknown account should fail")
        r = show("fill_field birthday '1992-02-30' (expected to fail)",
                 espo.fill_field(RECORD, "birthday", "1992-02-30"))
        expect(not r["ok"], "invalid date should fail")
        r = show("fill_field createdAt (expected to fail)", espo.fill_field(RECORD, "createdAt", "x"))
        expect(not r["ok"], "unknown field should fail")
        r = show("fill_field Quote.number (read-only, expected to fail)", espo.fill_field("Quote", "number", "x"))
        expect(not r["ok"] and "read-only" in r["did"], "read-only field should fail")
        # The account search is a name prefix search, so a prefix shared by
        # several (not yet linked) accounts must come back ambiguous.
        prefix = ambiguous_prefix(sess, exclude=expected_screen.get("accounts", []))
        if prefix:
            r = show(f"fill_field accounts {prefix!r} (ambiguous, expected to fail)",
                     espo.fill_field(RECORD, "accounts", prefix))
            expect(not r["ok"] and "Several" in r["did"], "ambiguous account should list candidates")
        else:
            print("--- (no shared 2-letter account prefix found; ambiguity check skipped)")

        # read everything back
        screen = show("read_screen", espo.read_screen(), full=True)["screen"]
        for name, want in expected_screen.items():
            got = screen["values"].get(name)
            expect(got == want, f"read back {name}: expected {want!r}, got {got!r}")
        expect(set(screen["values"]) - read_only == set(map_fields),
               f"read_screen fields {sorted(screen['values'])} != map fields")

        r = show("cancel_form", espo.cancel_form())
        expect(r["ok"], "cancel_form")

        # nothing saved
        found = sess.api_get(
            "api/v1/Contact?select=id&where[0][type]=equals&where[0][attribute]=lastName"
            f"&where[0][value]={quote(last_name)}")
        # (EspoCRM may answer total=-2, "not counted", so check the list itself)
        rows = (found["body"] or {}).get("list")
        print(f"--- contacts with lastName {last_name!r}: {len(rows) if rows is not None else '?'}; "
              f"write requests sent: {writes or 'none'}")
        expect(found["status"] == 200 and rows == [], "a contact was saved")
        expect(not writes, f"write requests were sent: {writes}")
    finally:
        espo.close()

    print("RESULT:", "SUCCESS" if not failures else f"FAILURE ({len(failures)}): {failures}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
