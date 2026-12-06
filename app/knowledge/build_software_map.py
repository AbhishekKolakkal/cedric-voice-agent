"""Build knowledge/software.json (the "software map") from captured API data.

Usage:
    .venv/bin/python -m app.knowledge.build_software_map [--raw DIR] [--out FILE]

Inputs (written by scripts/capture_api.py):
    raw/Settings.json, raw/Metadata.json, raw/I18n.json,
    raw/layouts/<Type>.detail.json

Only structure is stored (menu, labels, field definitions), never record data.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.knowledge.menu import flatten_tab_list  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
ENUM_TYPES = {"enum", "multiEnum", "array", "checklist"}
# Site-wide formatting settings the browser tools need (e.g. to type dates).
SITE_SETTING_KEYS = ("dateFormat", "timeFormat", "timeZone", "weekStart", "personNameFormat", "language")

log = logging.getLogger("build_software_map")


# ---------------------------------------------------------------- labels ----

def humanize(name: str) -> str:
    """'MeetingScheduler' -> 'Meeting Scheduler', 'addressCity' -> 'Address City'."""
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name).split()
    return " ".join(w[:1].upper() + w[1:] for w in words)


def page_label(i18n: dict, type_: str) -> tuple[str, bool]:
    """Plural menu label from I18n; returns (label, found_in_i18n)."""
    g = i18n.get("Global", {})
    for key in ("scopeNamesPlural", "scopeNames"):
        label = (g.get(key) or {}).get(type_)
        if label:
            return label, True
    return humanize(type_), False


def field_label(i18n: dict, type_: str, field: str) -> str:
    for scope in (type_, "Global"):
        label = ((i18n.get(scope) or {}).get("fields") or {}).get(field)
        if label:
            return label
    return humanize(field)


# --------------------------------------------------------------- layouts ----

def layout_field_names(layout: Any) -> list[str]:
    """Field names in a detail layout, in form order, without duplicates.

    Layout = list of panels; each panel has "rows" (list of rows); each row is a
    list of cells, where a cell is either {"name": ...} or false (empty slot).
    """
    names: list[str] = []
    if not isinstance(layout, list):
        return names
    for panel in layout:
        if not isinstance(panel, dict):
            continue
        for row in panel.get("rows") or []:
            for cell in row or []:
                if isinstance(cell, dict) and cell.get("name") and cell["name"] not in names:
                    names.append(cell["name"])
    return names


# ------------------------------------------------------- composite fields ----

def composite_parts(field: str, field_type: str, metadata: dict, settings: dict) -> list[str]:
    """Sub-field names a user fills in for a composite field.

    Uses Metadata.fields[<type>]: only types flagged composite are expanded, the
    parts come from actualFields, and "naming" decides how the attribute name is
    built: "prefix" -> part + Field ("first" + "Name" = firstName), otherwise
    field + Part ("address" + "Street" = addressStreet).
    """
    type_def = (metadata.get("fields") or {}).get(field_type) or {}
    if not type_def.get("composite"):
        return []
    parts = [p for p in type_def.get("actualFields") or [] if p]
    if field_type == "personName":
        # middle name only appears on forms when the name format includes it
        fmt = (settings.get("personNameFormat") or "").lower()
        if "middle" not in fmt:
            parts = [p for p in parts if p != "middle"]
    if type_def.get("naming") == "prefix":
        return [p + field[:1].upper() + field[1:] for p in parts]
    return [field + p[:1].upper() + p[1:] for p in parts]


# ---------------------------------------------------------- dynamic logic ----

def dynamic_logic(metadata: dict, type_: str) -> dict[str, dict]:
    """Per-field conditional rules (required / readOnly / visible / ...).

    EspoCRM keeps these in Metadata.logicDefs[Type].fields (current) and
    Metadata.clientDefs[Type].dynamicLogic.fields (legacy). Both are merged per
    field and rule kind; logicDefs wins on conflict.
    """
    legacy = (((metadata.get("clientDefs") or {}).get(type_) or {}).get("dynamicLogic") or {}).get("fields") or {}
    current = (((metadata.get("logicDefs") or {}).get(type_) or {}).get("fields")) or {}
    merged: dict[str, dict] = {}
    for source in (legacy, current):
        for field, rules in source.items():
            if isinstance(rules, dict):
                merged.setdefault(field, {}).update(rules)
    return merged


# --------------------------------------------------------------- builders ----

def resolve_options(fdef: dict, metadata: dict, type_: str, name: str) -> tuple[list | None, str | None, str | None]:
    """(options, scope, field) where the options are defined.

    Handles options given directly, by reference ("optionsReference":
    "Account.industry"), and the language list (Knowledge Base language uses
    Metadata.app.language.list through its view).
    """
    if fdef.get("options") is not None:
        return list(fdef["options"]), type_, name
    ref = fdef.get("optionsReference")
    if isinstance(ref, str) and "." in ref:
        rtype, rfield = ref.split(".", 1)
        rdef = (((metadata.get("entityDefs") or {}).get(rtype) or {}).get("fields") or {}).get(rfield) or {}
        if rdef.get("options") is not None:
            return list(rdef["options"]), rtype, rfield
    if name == "language" and "language" in (fdef.get("view") or ""):
        langs = (((metadata.get("app") or {}).get("language") or {}).get("list"))
        if langs:
            return list(langs), "Global", "language"
    return None, None, None


def option_labels(i18n: dict, values: list, sources: list[tuple[str, str]]) -> dict[str, str]:
    """Spoken labels for option values ("afterRecordCreated" -> "After record created").
    Only values whose label differs from the value are returned."""
    out: dict[str, str] = {}
    for v in values:
        for scope, field in sources:
            label = (((i18n.get(scope) or {}).get("options") or {}).get(field) or {}).get(v)
            if label:
                if label != v:
                    out[v] = label
                break
    return out


def link_columns(fdef: dict, link: dict, i18n: dict) -> list[dict]:
    """Per-link values of a linkMultiple field (stored on the relationship), e.g.
    Contact.accounts: role ("Title") and isInactive ("Inactive").

    fdef["columns"] maps column -> the attribute that shows it on the linked
    record's side (role -> contactRole on Account); its label comes from there.
    The type (and length) comes from the link's additionalColumns."""
    columns = fdef.get("columns")
    if not isinstance(columns, dict):
        return []
    extra = link.get("additionalColumns") or {}
    target = link.get("entity")
    out = []
    for col, attr in columns.items():
        cdef = extra.get(col) or {}
        label = (((i18n.get(target) or {}).get("fields") or {}).get(attr) if target and attr else None) \
            or humanize(col)
        item = {"name": col, "label": label, "type": cdef.get("type", "varchar")}
        if cdef.get("len"):
            item["max_length"] = cdef["len"]
        out.append(item)
    return out


def field_entry(name: str, fdef: dict, i18n: dict, type_: str,
                part_of: str | None = None, parent_def: dict | None = None,
                logic: dict | None = None, metadata: dict | None = None) -> dict:
    metadata = metadata or {}
    ftype = fdef.get("type")
    entry: dict[str, Any] = {
        "name": name,
        "label": field_label(i18n, type_, name),
        "type": ftype,
        "required": bool(fdef.get("required", False)),
        "read_only": bool(fdef.get("readOnly", False) or (parent_def or {}).get("readOnly", False)),
    }
    if ftype in ENUM_TYPES:
        options, src_type, src_field = resolve_options(fdef, metadata, type_, name)
        if options is not None:
            entry["options"] = [o for o in options if o not in ("", None)]
            labels = option_labels(i18n, entry["options"],
                                   [(type_, name), (src_type, src_field), ("Global", src_field or name)])
            if labels:
                entry["option_labels"] = labels
            if src_type and (src_type, src_field) != (type_, name):
                entry["options_from"] = f"{src_type}.{src_field}"
        else:
            entry["options_dynamic"] = True      # filled in by the UI at runtime
    links = ((metadata.get("entityDefs") or {}).get(type_) or {}).get("links") or {}
    if ftype in ("link", "linkMultiple", "linkOne"):
        target = (links.get(name) or {}).get("entity")
        if target:
            entry["link_to"] = target
    if ftype == "linkMultiple" and fdef.get("columns"):
        cols = link_columns(fdef, links.get(name) or {}, i18n)
        if cols:
            entry["columns"] = cols
    if ftype == "linkParent":
        allowed = fdef.get("entityList") or (links.get(name) or {}).get("entityList")
        if allowed:
            entry["link_to_any_of"] = list(allowed)
    default = fdef.get("default")
    if isinstance(default, str) and default.startswith("javascript:"):
        entry["default_dynamic"] = True          # computed by the UI (e.g. "now + 15 min")
    elif default not in (None, "", []):
        entry["default"] = default
    if ftype in ("email", "phone"):
        entry["multiple"] = True                 # several addresses / numbers, one primary
    if ftype == "phone":
        types = fdef.get("typeList") or []
        if types:
            entry["phone_types"] = types
        if fdef.get("defaultType"):
            entry["default_phone_type"] = fdef["defaultType"]
    help_text = ((i18n.get(type_) or {}).get("tooltips") or {}).get(name)
    if help_text:
        entry["help"] = help_text
    if part_of:
        entry["part_of"] = part_of
        entry["part_of_label"] = field_label(i18n, type_, part_of)
    if logic:
        # Conditional rules; for composite parts these are the parent field's
        # rules (see part_of). "required"/"read_only" above are the static flags.
        entry["dynamic_logic"] = logic
    return entry


def form_fields(type_: str, layout: Any, metadata: dict, i18n: dict, settings: dict) -> list[dict]:
    fields_def = metadata["entityDefs"][type_].get("fields") or {}
    logic = dynamic_logic(metadata, type_)
    side_names = {c.get("name") for panel in (layout if isinstance(layout, list) else [])
                  if isinstance(panel, dict) and panel.get("cedric_side")
                  for row in panel.get("rows") or [] for c in row or [] if isinstance(c, dict)}
    out: list[dict] = []
    for name in layout_field_names(layout):
        fdef = fields_def.get(name)
        if fdef is None:
            if name not in side_names:     # e.g. side-panel items that aren't fields
                log.warning("%s layout has %r which is not in entityDefs; skipped", type_, name)
            continue
        parts = composite_parts(name, fdef.get("type", ""), metadata, settings)
        if not parts:
            entry = field_entry(name, fdef, i18n, type_, logic=logic.get(name), metadata=metadata)
            if name in side_names:
                entry["panel"] = "side"
            out.append(entry)
            continue
        for part in parts:
            pdef = fields_def.get(part)
            if pdef is None:
                log.warning("%s.%s: expected sub-field %r not in entityDefs; skipped", type_, name, part)
                continue
            out.append(field_entry(part, pdef, i18n, type_, part_of=name, parent_def=fdef,
                                   logic=logic.get(part) or logic.get(name), metadata=metadata))
    return out


def permissions(acl_entry: Any) -> dict | None:
    """What the demo user may do with a record type, from the ACL table."""
    if isinstance(acl_entry, dict):
        return {k: acl_entry[k] for k in ("create", "read", "edit", "delete") if k in acl_entry}
    if isinstance(acl_entry, bool):
        return {"access": acl_entry}
    return None


def home_page(app_user: dict, i18n: dict) -> dict:
    dashlet_names = (i18n.get("Global") or {}).get("dashlets") or {}
    return {
        "type": "Home",
        "label": "Home",
        "group": None,
        "url": "#Home",
        "is_record": False,
        "dashboards": [
            {"name": tab.get("name"),
             "panels": [p.get("title") or dashlet_names.get(p.get("type")) or humanize(p.get("type") or "")
                        for p in tab.get("panels") or []]}
            for tab in app_user.get("dashboard") or []
        ],
    }


def build_software_map(settings: dict, metadata: dict, i18n: dict,
                       layouts: dict[str, Any], app_user: dict | None = None) -> dict:
    entity_defs = metadata.get("entityDefs") or {}
    acl = (app_user or {}).get("acl_table") or {}
    pages = []
    if app_user:
        pages.append(home_page(app_user, i18n))
    for item in flatten_tab_list(settings.get("tabList") or []):
        type_ = item["type"]
        label, label_found = page_label(i18n, type_)
        page: dict[str, Any] = {
            "type": type_,
            "label": label,
            "group": item["group"],
            "url": f"#{type_}",
            "is_record": type_ in entity_defs,
        }
        if not label_found:
            page["label_source"] = "generated"
        perms = permissions(acl.get(type_))
        if perms is not None:
            page["permissions"] = perms
        if page["is_record"]:
            if type_ in layouts:
                page["form_fields"] = form_fields(type_, layouts[type_], metadata, i18n, settings)
            else:
                log.warning("no detail layout captured for %s; form_fields left empty", type_)
                page["form_fields"] = []
                page["layout_missing"] = True
        pages.append(page)
    site = {k: settings.get(k) for k in SITE_SETTING_KEYS if k in settings}
    return {"version": 2, "site": site, "pages": pages}


# --------------------------------------------------------------------- CLI ----

def with_side_panel(detail: Any, side: Any) -> Any:
    """Append the side-panel layout (a flat list like [{"name": ":assignedUser"},
    {"name": "teams"}]) to the detail layout as one extra panel marked "side".
    A leading ":" on a name marks a built-in panel item and is dropped."""
    if not isinstance(detail, list) or not isinstance(side, list):
        return detail
    names = [str(i.get("name", "")).lstrip(":") for i in side if isinstance(i, dict) and i.get("name")]
    if not names:
        return detail
    return [*detail, {"rows": [[{"name": n}] for n in names], "cedric_side": True}]


def load_raw(raw_dir: Path) -> tuple[dict, dict, dict, dict[str, Any], dict | None]:
    read = lambda p: json.loads(p.read_text(encoding="utf-8"))
    layouts = {}
    for p in sorted((raw_dir / "layouts").glob("*.detail.json")):
        type_ = p.name.split(".")[0]
        side = raw_dir / "layouts" / f"{type_}.side.json"
        layouts[type_] = with_side_panel(read(p), read(side)) if side.exists() else read(p)
    app_user = read(raw_dir / "AppUser.json") if (raw_dir / "AppUser.json").exists() else None
    return (read(raw_dir / "Settings.json"), read(raw_dir / "Metadata.json"), read(raw_dir / "I18n.json"),
            layouts, app_user)


def summary(software: dict, show_type: str = "Contact") -> str:
    pages = software["pages"]
    records = [p for p in pages if p["is_record"]]
    lines = [f"pages: {len(pages)} (menu pages + Home)" if pages and pages[0]["type"] == "Home"
             else f"menu pages: {len(pages)}", f"record types: {len(records)}"]
    page = next((p for p in pages if p["type"] == show_type), None)
    if page and page.get("is_record"):
        lines.append(f"{show_type} form fields ({len(page['form_fields'])}):")
        for f in page["form_fields"]:
            extra = []
            if f["required"]:
                extra.append("REQUIRED")
            if f["read_only"]:
                extra.append("read-only")
            if f.get("part_of"):
                extra.append(f"part of {f['part_of']}")
            if "options" in f:
                extra.append(f"options={f['options']}")
            if f.get("dynamic_logic"):
                extra.append(f"conditional: {', '.join(sorted(f['dynamic_logic']))}")
            lines.append(f"  {f['name']:<20} {f['type']:<13} {f['label']:<14} {', '.join(extra)}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--raw", type=Path, default=ROOT / "raw")
    ap.add_argument("--out", type=Path, default=ROOT / "knowledge" / "software.json")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    software = build_software_map(*load_raw(args.raw))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(software, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {args.out}")
    print(summary(software))
    return 0


if __name__ == "__main__":
    sys.exit(main())
