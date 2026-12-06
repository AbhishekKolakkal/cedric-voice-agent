"""Flatten EspoCRM's Settings.tabList into menu items."""
from __future__ import annotations

from typing import Any

SKIP = {"_delimiter_"}


def flatten_tab_list(tab_list: list[Any]) -> list[dict[str, Any]]:
    """Return [{"type": str, "group": str | None}] in menu order.

    tabList mixes plain strings, divider objects ({"type": "divider", "text": ...})
    and group objects ({"type": "group", "text": ..., "itemList": [...]}).
    Items after a divider belong to that divider's group until the next divider;
    items inside a group object belong to that group. Dividers themselves and
    "_delimiter_" are skipped. Duplicates keep their first position.
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(item: Any, group: str | None) -> None:
        if not isinstance(item, str) or item in SKIP or item in seen:
            return
        seen.add(item)
        out.append({"type": item, "group": group})

    current_divider: str | None = None
    for item in tab_list or []:
        if isinstance(item, str):
            add(item, current_divider)
        elif isinstance(item, dict):
            kind = item.get("type")
            text = item.get("text") or None
            if kind == "divider":
                current_divider = text
            elif kind == "group" or "itemList" in item:
                for sub in item.get("itemList") or []:
                    add(sub, text or current_divider)
    return out
