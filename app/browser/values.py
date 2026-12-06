"""Pure value helpers for filling EspoCRM fields (no browser, unit-tested).

- match_option: map what a user said to one enum option ("doctor" -> "Dr.").
- iso_to_site_date / site_date_to_iso: convert between ISO dates and the
  site's moment.js-style date format (e.g. "MM/DD/YYYY" from Settings.dateFormat).
- pick_link_candidate: decide which autocomplete suggestion (if any) to select.
"""
from __future__ import annotations

import re
from datetime import date

# Spoken words -> the abbreviation they stand for. Applied to the user's value
# before matching, so "doctor" matches an option "Dr.".
ALIASES = {
    "doctor": "dr",
    "mister": "mr",
    "missus": "mrs",
    "misses": "mrs",
    "mistress": "mrs",
    "miz": "ms",
}


def normalize(text: str) -> str:
    """Lowercase, drop punctuation, collapse whitespace: 'Dr.' -> 'dr'."""
    text = re.sub(r"[^\w\s]", " ", str(text).lower().replace("_", " "))
    return " ".join(text.split())


def match_option(value: str, options: list[str]) -> str | None:
    """Return the single option the value refers to, or None.

    Order: exact normalized match, alias match, then a unique option that
    starts with the value (at least 2 characters). Ambiguous -> None.
    """
    real = [o for o in options if o not in ("", None)]
    want = normalize(value)
    if not want:
        return None
    by_norm: dict[str, list[str]] = {}
    for o in real:
        by_norm.setdefault(normalize(o), []).append(o)

    for candidate in (want, ALIASES.get(want)):
        if candidate and len(by_norm.get(candidate, [])) == 1:
            return by_norm[candidate][0]

    if len(want) >= 2:
        prefixed = [o for o in real if normalize(o).startswith(want)]
        if len(prefixed) == 1:
            return prefixed[0]
    return None


# ------------------------------------------------------------------ dates ----

_MONTHS = ["January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December"]
_TOKEN_RE = re.compile(r"YYYY|YY|MMMM|MMM|MM|M|DD|D|\[[^\]]*\]")


def iso_to_site_date(iso: str, fmt: str) -> str:
    """'1992-03-03' + 'MM/DD/YYYY' -> '03/03/1992'. Raises ValueError if not a real date."""
    d = date.fromisoformat(str(iso).strip())
    values = {
        "YYYY": f"{d.year:04d}", "YY": f"{d.year % 100:02d}",
        "MMMM": _MONTHS[d.month - 1], "MMM": _MONTHS[d.month - 1][:3],
        "MM": f"{d.month:02d}", "M": str(d.month),
        "DD": f"{d.day:02d}", "D": str(d.day),
    }
    return _TOKEN_RE.sub(lambda m: m.group(0)[1:-1] if m.group(0).startswith("[") else values[m.group(0)], fmt)


def site_date_to_iso(text: str, fmt: str) -> str | None:
    """Inverse of iso_to_site_date; None if text does not match the format."""
    parts: dict[str, str] = {}
    pattern = ""
    pos = 0
    group_re = {
        "YYYY": r"(?P<YYYY>\d{4})", "YY": r"(?P<YY>\d{2})",
        "MMMM": r"(?P<MMMM>[A-Za-z]+)", "MMM": r"(?P<MMM>[A-Za-z]{3})",
        "MM": r"(?P<MM>\d{2})", "M": r"(?P<M>\d{1,2})",
        "DD": r"(?P<DD>\d{2})", "D": r"(?P<D>\d{1,2})",
    }
    for m in _TOKEN_RE.finditer(fmt):
        pattern += re.escape(fmt[pos:m.start()])
        tok = m.group(0)
        pattern += re.escape(tok[1:-1]) if tok.startswith("[") else group_re[tok]
        pos = m.end()
    pattern += re.escape(fmt[pos:])
    m = re.fullmatch(pattern, (text or "").strip())
    if not m:
        return None
    parts = {k: v for k, v in m.groupdict().items() if v is not None}
    try:
        year = int(parts["YYYY"]) if "YYYY" in parts else 2000 + int(parts["YY"])
        if "MMMM" in parts or "MMM" in parts:
            name = (parts.get("MMMM") or parts["MMM"]).lower()
            month = next(i + 1 for i, n in enumerate(_MONTHS) if n.lower().startswith(name[:3]))
        else:
            month = int(parts.get("MM") or parts["M"])
        day = int(parts.get("DD") or parts["D"])
        return date(year, month, day).isoformat()
    except (KeyError, ValueError, StopIteration):
        return None


# ------------------------------------------------------------------ links ----

def pick_link_candidate(value: str, suggestions: list[str]) -> tuple[str | None, list[str], str]:
    """Choose an autocomplete suggestion for a link field.

    Only an exact (case-insensitive) name match is ever selected. Returns
    (choice, candidates, kind):
      - "exact":     exactly one suggestion equals the value -> (it, [it])
      - "duplicate": several suggestions equal the value     -> (None, those)
      - "partial":   one suggestion, not equal to the value  -> (None, [it]); ask the user
      - "ambiguous": several non-equal suggestions           -> (None, all)
      - "none":      no suggestions                          -> (None, [])
    """
    want = (value or "").strip().casefold()
    exact = [s for s in suggestions if s.strip().casefold() == want]
    if len(exact) == 1:
        return exact[0], exact, "exact"
    if len(exact) > 1:
        return None, exact, "duplicate"
    if len(suggestions) == 1:
        return None, list(suggestions), "partial"
    if suggestions:
        return None, list(suggestions), "ambiguous"
    return None, [], "none"
