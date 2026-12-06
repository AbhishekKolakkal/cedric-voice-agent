"""Create a test contact in the EspoCRM demo, verify it, and print every result.

Usage: .venv/bin/python scripts/try_create_contact.py
Exits 0 only if every step returned ok=True.
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.browser import espo  # noqa: E402


def main() -> int:
    now = datetime.now()
    first = "Test"
    last = f"CedricTest {now:%Y-%m-%d %H:%M:%S}"   # all test contacts start with CedricTest
    email = f"test.agent.{int(time.time() * 1000)}@example.com"
    expected = {"firstName": first, "lastName": last, "emailAddress": email}

    steps = [
        ("open_demo", lambda: espo.open_demo()),
        ("open_page", lambda: espo.open_page("Contact")),
        ("start_create", lambda: espo.start_create("Contact")),
        ("fill_field firstName", lambda: espo.fill_field("Contact", "firstName", first)),
        ("fill_field lastName", lambda: espo.fill_field("Contact", "lastName", last)),
        ("fill_field emailAddress", lambda: espo.fill_field("Contact", "emailAddress", email)),
        ("save_record", lambda: espo.save_record()),
        ("verify_record", lambda: espo.verify_record(expected)),
    ]

    all_ok = True
    try:
        for label, step in steps:
            result = step()
            print(f"--- {label} ---")
            print(json.dumps(result, indent=2, ensure_ascii=False))
            if not result["ok"]:
                all_ok = False
                print(f"STOPPING: {label} failed")
                break
    finally:
        espo.close()

    print("RESULT:", "SUCCESS" if all_ok else "FAILURE")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
