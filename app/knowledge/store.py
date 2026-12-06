"""Read access to the software map (knowledge/software.json), plus spoken
aliases (knowledge/aliases.yaml) and Cedric's capabilities
(knowledge/capabilities.yaml), which live next to it.
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import yaml

DEFAULT_PATH = Path(__file__).resolve().parents[2] / "knowledge" / "software.json"
CAN_DO, CAN_EXPLAIN = "can_do", "can_explain"


@runtime_checkable
class KnowledgeStore(Protocol):
    def list_pages(self) -> list[dict[str, Any]]:
        """All pages in menu order (Home first), without form fields."""
        ...

    def get_page_info(self, page: str) -> dict[str, Any] | None:
        """Full entry for a page, looked up by type ("Contact"), url ("#Contact"),
        label ("Contacts") or spoken alias ("people"), case-insensitive. None if
        there is no such page."""
        ...

    def get_fields(self, record_type: str) -> list[dict[str, Any]]:
        """Form fields of a record type (exact type name). [] for menu pages that
        are not record types; KeyError if the type is not in the menu at all."""
        ...

    def get_field_info(self, record_type: str, field: str) -> dict[str, Any] | None:
        """One field, by name, label or alias; the page by any page name."""
        ...

    def resolve_page(self, page: str) -> str | None:
        """Page type for any page name (type, url, label, alias)."""
        ...

    def capabilities(self, page: str) -> dict[str, str]:
        """action -> "can_do" | "can_explain" for a page."""
        ...

    def spoken_names(self, kind: str | None = None) -> list[str]:
        """Field and/or page aliases (for speech-recognition key terms)."""
        ...

    def site_settings(self) -> dict[str, Any]:
        """Site-wide formats from Settings (dateFormat, timeFormat, ...)."""
        ...


def _key(text: str) -> str:
    t = re.sub(r"[^a-z0-9#&' -]", " ", (text or "").lower())
    t = " ".join(t.split())
    t = re.sub(r"^(?:the|my|our)\s+", "", t)
    t = re.sub(r"\s+(?:page|list|tab|section|screen)$", "", t)
    return t


def _beside(path: Path, name: str) -> Path:
    """`name` next to the map, else the repository's knowledge/ copy."""
    local = path.parent / name
    return local if local.exists() else DEFAULT_PATH.parent / name


def _load_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


class JsonKnowledgeStore:
    def __init__(self, path: Path | str = DEFAULT_PATH, aliases_path: Path | str | None = None,
                 capabilities_path: Path | str | None = None):
        path = Path(path)
        data = json.loads(path.read_text(encoding="utf-8"))
        self._pages: list[dict[str, Any]] = data["pages"]
        self._site: dict[str, Any] = data.get("site") or {}
        self._by_type = {p["type"]: p for p in self._pages}
        aliases = _load_yaml(Path(aliases_path) if aliases_path else _beside(path, "aliases.yaml"))
        caps = _load_yaml(Path(capabilities_path) if capabilities_path else _beside(path, "capabilities.yaml"))

        # page name index: type, url, label, plural/singular label, aliases
        self._page_index: dict[str, str] = {}
        for p in self._pages:
            for name in (p["type"], p["url"], p["label"], re.sub(r"s$", "", p["label"])):
                self._page_index.setdefault(_key(name), p["type"])
        self._page_aliases: dict[str, list[str]] = {}
        for type_, names in (aliases.get("pages") or {}).items():
            if type_ in self._by_type:
                self._page_aliases[type_] = list(names or [])
                for n in names or []:
                    self._page_index.setdefault(_key(n), type_)

        self._field_aliases: dict[str, dict[str, str]] = {
            scope: {_key(k): v for k, v in (m or {}).items()}
            for scope, m in (aliases.get("fields") or {}).items()
        }
        self._caps_default = caps.get("default", CAN_EXPLAIN)
        self._caps_actions = list(caps.get("actions") or ["open", "explain", "create", "fill", "edit", "delete"])
        self._caps = caps.get("pages") or {}

    # ---- pages -------------------------------------------------------------
    def resolve_page(self, page: str) -> str | None:
        key = _key(page or "")
        if key in self._page_index:
            return self._page_index[key]
        return self._page_index.get(key.lstrip("#"))

    def capabilities(self, page: str) -> dict[str, str]:
        type_ = self.resolve_page(page) or page
        out = {a: self._caps_default for a in self._caps_actions}
        out.update(self._caps.get("*") or {})
        out.update(self._caps.get(type_) or {})
        return out

    def list_pages(self) -> list[dict[str, Any]]:
        out = []
        for p in self._pages:
            entry = {k: v for k, v in p.items() if k not in ("form_fields", "dashboards")}
            entry["aliases"] = self._page_aliases.get(p["type"], [])
            entry["cedric_can"] = self.capabilities(p["type"])
            out.append(entry)
        return out

    def get_page_info(self, page: str) -> dict[str, Any] | None:
        type_ = self.resolve_page(page)
        if type_ is None:
            return None
        info = copy.deepcopy(self._by_type[type_])
        info["aliases"] = self._page_aliases.get(type_, [])
        info["cedric_can"] = self.capabilities(type_)
        return info

    def get_fields(self, record_type: str) -> list[dict[str, Any]]:
        page = self._by_type.get(record_type)
        if page is None:
            raise KeyError(f"unknown page type: {record_type!r}")
        return copy.deepcopy(page.get("form_fields", []))

    # ---- fields ------------------------------------------------------------
    def get_field_info(self, record_type: str, field: str) -> dict[str, Any] | None:
        type_ = self.resolve_page(record_type)
        if type_ is None:
            return None
        fields = self._by_type[type_].get("form_fields") or []
        by_name = {f["name"]: f for f in fields}
        key = _key(field)
        found = by_name.get(field)
        if found is None:
            found = next((f for f in fields if _key(f["label"]) == key or _key(f["name"]) == key), None)
        if found is None:
            for scope in (type_, "*"):
                target = (self._field_aliases.get(scope) or {}).get(key)
                if target in by_name:
                    found = by_name[target]
                    break
        if found is None:
            return None
        info = copy.deepcopy(found)
        info["record_type"] = type_
        return info

    def spoken_names(self, kind: str | None = None) -> list[str]:
        """Aliases: kind="fields" (common + Contact field aliases), "pages", or both
        (fields first: they matter most when dictating a form)."""
        fields = [n for scope in ("*", "Contact") for n in (self._field_aliases.get(scope) or {})]
        pages = [n for ns in self._page_aliases.values() for n in ns]
        names = fields if kind == "fields" else pages if kind == "pages" else fields + pages
        return list(dict.fromkeys(names))

    def site_settings(self) -> dict[str, Any]:
        return dict(self._site)
