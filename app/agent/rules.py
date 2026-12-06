"""Conversation rules enforced in code (pure functions, unit-tested).

The prompt asks the model to follow these too, but the graph does not rely on
it: confirmation detection, the "saved" claim check, and what verify_record
compares are all decided here.
"""
from __future__ import annotations

import re
from typing import Any

from app.browser.values import site_date_to_iso

# A user message counts as confirmation only if, after normalising, it is
# exactly one of these. "yes but change the email" is therefore NOT a yes.
_YES = {
    "yes", "yes please", "yep", "yeah", "yup", "sure", "ok", "okay",
    "correct", "that's correct", "thats correct", "that is correct", "right", "that's right",
    "save it", "save", "please save", "please save it", "save it please", "yes save it", "yes save",
    "go ahead", "go ahead and save", "go ahead and save it", "yes go ahead", "do it", "yes do it",
    "confirm", "confirmed", "yes confirm",
    "create anyway", "save anyway", "yes create anyway", "yes save anyway", "create it anyway",
}


def _norm(text: str) -> str:
    text = (text or "").lower().replace("’", "'")
    text = re.sub(r"[^\w\s']", " ", text)
    return " ".join(text.split())


def is_clear_yes(text: str) -> bool:
    return _norm(text) in _YES


_SAVE_INTENT = re.compile(
    r"\b(?:save|saving|store|submit|finish|finished|done|create it|that's all|thats all|that is all)\b")
_SAVE_NEGATION = re.compile(r"\b(?:don't|dont|do not|not|no|wait|later|hold|stop)\b")


def asks_to_save(text: str) -> bool:
    """True if the user's message asks to save/finish (and doesn't negate it).

    read_back is only allowed in reply to such a message, so the agent cannot
    read back on its own and then treat the user's "save it" as the confirmation.
    """
    t = _norm(text)
    return bool(_SAVE_INTENT.search(t)) and not _SAVE_NEGATION.search(t)


# Positive claims that the record is saved/created. Used to stop the agent from
# telling the user "saved" before verify_record has succeeded.
_SAVED_CLAIM = re.compile(
    r"\b(?:(?:has been|have been|was|were|is now|is|are|been)\s+(?:successfully\s+)?(?:saved|created)"
    r"|successfully\s+(?:saved|created)"
    r"|(?:i(?:'ve| have)|we(?:'ve| have))\s+(?:just\s+)?(?:saved|created)"
    # bare "I/we saved|created" only with an object: "contacts we created" is not a claim
    r"|\b(?:i|we)\s+(?:just\s+)?(?:saved|created)\s+(?:it|the|your|this|that|a|an)\b"
    r"|^\s*(?:saved|created)\b)",
    re.IGNORECASE,
)
_NEGATION = re.compile(r"\b(?:not|n't|never|nothing|no|before|until|once|after|if|when|yet)\b", re.IGNORECASE)


def claims_saved(reply: str) -> bool:
    """True if the reply asserts the record is saved (ignores negated/conditional mentions)."""
    for sentence in re.split(r"(?<=[.!?])\s+", reply or ""):
        if _SAVED_CLAIM.search(sentence) and not _NEGATION.search(sentence):
            return True
    return False


# Field types whose values the API returns in the same form we can compare.
_VERIFY_TEXT_TYPES = {"varchar", "text", "email", "url", "enum"}


def build_expected(draft: dict[str, dict], fields: list[dict], date_format: str | None) -> dict[str, Any]:
    """Values verify_record should find via the API, built from the filled draft."""
    by_name = {f["name"]: f for f in fields}
    expected: dict[str, Any] = {}
    for name, entry in draft.items():
        meta = by_name.get(name)
        if not meta or entry.get("status") != "filled":
            continue
        value = entry.get("value")
        if value in (None, "", []):
            continue
        if meta["type"] in _VERIFY_TEXT_TYPES:
            expected[name] = value
        elif meta["type"] == "date" and date_format:
            iso = site_date_to_iso(str(value), date_format)
            if iso:
                expected[name] = iso
    return expected


def missing_required(values: dict[str, Any], fields: list[dict]) -> list[dict]:
    """Required (static) form fields that are empty on the screen."""
    return [f for f in fields if f.get("required") and not f.get("read_only")
            and values.get(f["name"]) in (None, "", [])]


def summarize(values: dict[str, Any], fields: list[dict]) -> str:
    """'First Name: Rohan; Last Name: Sharma' for the non-empty fields, in form order."""
    parts = []
    for f in fields:
        v = values.get(f["name"])
        if v in (None, "", []):
            continue
        if isinstance(v, list):
            v = ", ".join(map(str, v))
        parts.append(f"{f['label']}: {v}")
    return "; ".join(parts)


# ------------------------------------------------------- bare corrections ----
# "no, Rohan" names no field. The app decides which field it corrects by
# comparing the new value with the values filled in the previous turn.

from difflib import SequenceMatcher  # noqa: E402

_CORRECTION = re.compile(
    r"^(?:no+|nope|nah|sorry|oops|actually|i said|i meant)\b[\s,.:;!-]*"
    r"(?:(?:no|sorry|actually)\b[\s,.:;!-]*)?"
    r"(?:it'?s\s+|it is\s+|i said\s+|i meant\s+|make it\s+|change it to\s+)?"
    r"(?P<value>.+?)[\s.!]*$",
    re.IGNORECASE,
)
_NOT_A_VALUE = re.compile(r"\b(?:save|cancel|don't|dont|do not|stop|delete|yes|wait|never ?mind|field)\b",
                          re.IGNORECASE)
_SPELLED = re.compile(r"^(?:[A-Za-z][\s.\-]+)+[A-Za-z]$")
_GENERIC_FIELD_WORDS = ("name", "email", "phone", "address", "account", "birthday", "salutation")


def despell(value: str) -> str:
    """'R-O-H-A-N' / 'r o h a n' -> 'Rohan'; anything else unchanged."""
    v = value.strip()
    if _SPELLED.match(v):
        letters = re.sub(r"[\s.\-]+", "", v)
        return letters[:1].upper() + letters[1:].lower()
    return v


def bare_correction_value(text: str, field_labels: list[str]) -> str | None:
    """The corrected value if the message is a correction that names no field."""
    t = (text or "").strip()
    m = _CORRECTION.match(t)
    if not m:
        return None
    value = despell(m.group("value").strip(" ,.!"))
    low = t.lower()
    words = [w.lower() for w in field_labels] + list(_GENERIC_FIELD_WORDS)
    if not value or _NOT_A_VALUE.search(value) or len(value.split()) > 4:
        return None
    if any(re.search(rf"\b{re.escape(w)}\b", low) for w in words if w):
        return None   # a field is named: not a bare correction
    return value


def similarity(a: str, b: str) -> float:
    """Name-like similarity: edit ratio plus bonuses for same first letter and length."""
    a = re.sub(r"[^a-z0-9@.]", "", str(a).lower())
    b = re.sub(r"[^a-z0-9@.]", "", str(b).lower())
    if not a or not b:
        return 0.0
    score = SequenceMatcher(None, a, b).ratio()
    if a[0] == b[0]:
        score += 0.25
    if abs(len(a) - len(b)) <= 1:
        score += 0.1
    return score


CLEAR_MIN = 0.5      # best candidate must be at least this similar
SINGLE_MIN = 0.6     # a lone candidate must be at least this similar
CLEAR_MARGIN = 0.2   # ... and this much more similar than the runner-up


def resolve_correction(value: str, candidates: dict[str, Any]) -> tuple[str | None, list[tuple[str, float]]]:
    """Pick the field a bare correction applies to.

    candidates: {field: value filled in the previous turn}. Returns
    (field, ranking) when one field is clearly the most similar (or the only
    one), else (None, ranking) and the agent must ask.
    """
    texty = {f: v for f, v in candidates.items() if isinstance(v, str) and v}
    if len(texty) == 1:
        (field, v), = texty.items()
        score = round(similarity(value, v), 2)
        # One candidate still has to look like a correction of it ("Smyth" for
        # "Smith"), not an unrelated value ("Rohan" for "Muumlauller").
        return (field if score >= SINGLE_MIN else None), [(field, score)]
    ranking = sorted(((f, round(similarity(value, v), 2)) for f, v in texty.items()),
                     key=lambda x: x[1], reverse=True)
    if not ranking:
        return None, []
    best = ranking[0]
    second = ranking[1][1] if len(ranking) > 1 else 0.0
    if best[1] >= CLEAR_MIN and best[1] - second >= CLEAR_MARGIN:
        return best[0], ranking
    return None, ranking


def same_value(a: Any, b: Any) -> bool:
    norm = lambda s: re.sub(r"[^a-z0-9@.]", "", despell(str(s)).lower())
    return norm(a) == norm(b)


# --------------------------------------------------- agent's own questions ----

_YES_NO_START = re.compile(
    r"^(?:should|shall|do|does|did|would|will|can|could|is|are|was|may|want|okay to|ok to)\b", re.IGNORECASE)


def pending_yes_no_question(reply: str) -> str | None:
    """The yes/no question the agent ended its reply with ("Should I discard the
    draft?"), or None. "Anything else, like email or phone?" is an open prompt
    for more data, not a yes/no question."""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", (reply or "").strip()) if s.strip()]
    if not sentences or not sentences[-1].endswith("?"):
        return None
    last = sentences[-1]
    if re.match(r"^(?:anything else|what|which|who|where|when|how)\b", last, re.IGNORECASE):
        return None
    return last if _YES_NO_START.match(last) else None


# ---------------------------------------------------------------- spelling ----
# Decodes spelled-out names in a transcript: "P-U-S-H-P-A", "M U umlaut double L
# E R", "M-U-U-M-L-A-U-L-L-E-R" (the STT spelling out the word "umlaut"),
# "capital D", "dash", "space".

_UMLAUT = {"a": "ä", "o": "ö", "u": "ü"}
_UMLAUT_LETTERS = ["u", "m", "l", "a", "u"]      # optionally followed by "t"
_SPELL_WORDS = {"double", "capital", "dash", "hyphen", "space", "umlaut"}
_MIN_SPELLED_LETTERS = 3


def _spell_tokens(text: str) -> list[str]:
    """Lower-case tokens; 'M-U-L' (all single letters) is split into letters."""
    out: list[str] = []
    for raw in re.findall(r"[A-Za-zÀ-ÿ]+(?:-[A-Za-zÀ-ÿ]+)*", text or ""):
        parts = raw.split("-")
        if len(parts) > 1 and all(len(p) == 1 for p in parts):
            out.extend(p for p in parts)
        else:
            out.append(raw)
    return out


def _is_spell_token(tok: str) -> bool:
    return len(tok) == 1 or tok.lower() in _SPELL_WORDS


def _decode_run(tokens: list[str]) -> tuple[str, int]:
    """Decode one run of spelling tokens. Returns (value, number of letters)."""
    chars: list[str] = []          # decoded characters, lower case
    capital_at: set[int] = set()   # indexes forced upper case by "capital"
    word_start = {0}               # indexes that start a word (capitalised by default)
    i, letters = 0, 0
    toks = [t.lower() for t in tokens]
    while i < len(toks):
        t = toks[i]
        # vowel + U-M-L-A-U(-T) spelled out letter by letter -> umlaut vowel
        if (chars and chars[-1] in _UMLAUT and toks[i:i + 5] == _UMLAUT_LETTERS):
            chars[-1] = _UMLAUT[chars[-1]]
            i += 5
            if i < len(toks) and toks[i] == "t":
                i += 1
            continue
        if t == "umlaut":
            if chars and chars[-1] in _UMLAUT:
                chars[-1] = _UMLAUT[chars[-1]]
            i += 1
            continue
        if t == "double" and i + 1 < len(toks) and len(toks[i + 1]) == 1:
            chars += [toks[i + 1]] * 2
            letters += 2
            i += 2
            continue
        if t == "capital" and i + 1 < len(toks) and len(toks[i + 1]) == 1:
            capital_at.add(len(chars))
            chars.append(toks[i + 1])
            letters += 1
            i += 2
            continue
        if t in ("dash", "hyphen", "space"):
            chars.append("-" if t != "space" else " ")
            word_start.add(len(chars))
            i += 1
            continue
        if len(t) == 1:
            chars.append(t)
            letters += 1
        i += 1
    explicit_caps = bool(capital_at)
    out = []
    for idx, c in enumerate(chars):
        upper = idx in capital_at or (idx in word_start and (not explicit_caps or idx == 0))
        out.append(c.upper() if upper else c)
    return "".join(out).strip(" -"), letters


def decode_spelled(text: str) -> list[dict]:
    """All spelled-out names in a message: [{"raw": "M-U-U-M-L-A-U-L-L-E-R", "value": "Müller"}]."""
    tokens = _spell_tokens(text)
    found, i = [], 0
    while i < len(tokens):
        tok = tokens[i].lower()
        nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
        starts_run = (
            tok == "capital"
            or (len(tok) == 1 and tok not in ("a", "i"))
            # "a"/"I" are ordinary words unless another spelled letter follows
            or (tok in ("a", "i") and len(nxt) == 1)
        )
        if not starts_run:
            i += 1
            continue
        j = i
        while j < len(tokens) and _is_spell_token(tokens[j]):
            j += 1
        value, letters = _decode_run(tokens[i:j])
        if letters >= _MIN_SPELLED_LETTERS and value:
            found.append({"raw": " ".join(tokens[i:j]), "value": value})
        i = max(j, i + 1)
    return found


_SAY = {"ä": "A umlaut", "ö": "O umlaut", "ü": "U umlaut", "-": "dash", " ": "space"}


def letters_readback(value: str) -> str:
    """'Müller' -> 'M, U umlaut, L, L, E, R'; 'McDonald' -> 'M, C, capital D, ...'."""
    out = []
    for i, c in enumerate(value):
        inner_capital = c.isalpha() and c.isupper() and i > 0 and value[i - 1] not in " -"
        name = _SAY.get(c.lower(), c.upper())
        out.append(f"capital {name}" if inner_capital else name)
    return ", ".join(out)


def _translit(s: str) -> str:
    s = (s or "").lower()
    for a, b in (("ä", "a"), ("ö", "o"), ("ü", "u"), ("ß", "ss")):
        s = s.replace(a, b)
    return re.sub(r"[^a-z0-9]", "", s)


def spelled_conflict(value: str, spelled: list[dict]) -> str | None:
    """If `value` is a mangled version of something the user spelled - the raw
    letters ('Muumlauller') or the right letters with the wrong umlauts/case
    ('Muller', 'MÜLLER') - return the decoded spelling it should be."""
    for s in spelled or []:
        if value == s["value"]:
            return None
        raw_letters = re.sub(r"[^a-z]", "", s["raw"].lower().replace("double", "").replace("capital", "")
                             .replace("dash", "").replace("hyphen", "").replace("space", "").replace("umlaut", ""))
        if _translit(value) in (raw_letters, _translit(s["value"])):
            return s["value"]
    return None


# ------------------------------------------------------- step 9: more checks ----

def multiple_values(field_type: str, value: str) -> bool:
    """True if one value holds several emails / phone numbers ("a@x.com, b@y.com")."""
    v = str(value or "")
    if field_type == "email":
        return v.count("@") > 1
    if field_type == "phone":
        parts = [p for p in re.split(r"[,;/]|\band\b|\bor\b", v) if p.strip()]
        return sum(1 for p in parts if len(re.sub(r"\D", "", p)) >= 5) > 1
    return False


# Telling the visitor to operate the CRM themselves: they can only watch it.
_OPERATE = re.compile(
    r"\b(?:click|tap|press|hit|select|choose|scroll|drag|type|enter|edit|fill(?: in| out)?)\b"
    r"[^.?!]*\b(?:button|link|icon|menu|tab|field|form|box|list|page|crm|screen|record|save|create|cancel|edit)\b",
    re.IGNORECASE)
_YOU_DO_IT = re.compile(
    r"\byou(?:'ll| will)? (?:can|could|need to|have to|should|might want to|may want to)\b[^.?!]*"
    r"\b(?:yourself|in the crm|on the page|in espocrm|in the form|on the screen)\b", re.IGNORECASE)


def tells_visitor_to_operate(reply: str) -> bool:
    """True if the reply tells the visitor to click/type/edit in the CRM. The
    visitor only watches the CRM video; Cedric is the only one acting in it."""
    for sentence in re.split(r"(?<=[.!?])\s+", reply or ""):
        s = sentence.strip()
        if _YOU_DO_IT.search(s):
            return True
        # imperative ("Click Save", "Open Accounts and click Create") or "you can click ..."
        if _OPERATE.search(s) and (re.match(r"^(?:then |and |just |simply |now |please )?(?:click|tap|press|hit|"
                                            r"select|choose|scroll|drag|type|enter|edit|fill)\b", s, re.I)
                                   # "Open Accounts and click Create", "..., then type the name"
                                   or re.search(r"(?:\band|\bthen|,)\s+(?:click|tap|press|hit|type|drag|scroll)\b",
                                                s, re.I)
                                   or re.search(r"\byou (?:can|could|need to|should|have to|just) "
                                                r"(?:click|tap|press|hit|select|scroll|drag|type|enter|edit|fill)\b",
                                                s, re.I)):
            return True
    return False


_INTERNALS = re.compile(
    r"\b(?:my|the) (?:tools?|functions?|code|system prompt|instructions|software map|knowledge (?:base|store))\b"
    r"|\b(?:i|we) (?:look|looked) (?:it|things|that|this) up\b"
    r"|\bfield definitions\b|\bpage definitions\b|\bunder the hood\b|\bmy (?:internal|backend)\b"
    r"|\b(?:api|json|metadata|tool call|state note|app note)\b",
    re.IGNORECASE)


def describes_internals(reply: str) -> bool:
    """True if the reply talks about how Cedric works internally."""
    return bool(_INTERNALS.search(reply or ""))


# What each tool does, for "the reply denies something that just succeeded".
_ACTION_WORDS = {
    "reload_page": r"refresh|reload",
    "open_page": r"open|go to|navigate|show",
    "start_create": r"create|start|open a new",
    "start_edit": r"edit|change|open",
    "fill_field": r"fill|set|enter|add|change|put",
    "add_entry": r"add|enter",
    "set_entry": r"change|set|mark|make",
    "cancel_form": r"cancel|discard|leave",
    "save_record": r"save",
}
_DENIAL = r"(?:can(?:'|no)?t|cannot|unable to|not able to|couldn't|could not|didn't|did not|wasn't able to|no way to|don't have (?:a way|the ability) to)"


def denies_success(reply: str, succeeded: list[str]) -> str | None:
    """The tool whose success the reply denies ("I can't refresh" right after
    reload_page succeeded), or None."""
    for sentence in re.split(r"(?<=[.!?])\s+", reply or ""):
        for tool_name in dict.fromkeys(succeeded):
            words = _ACTION_WORDS.get(tool_name)
            if words and re.search(rf"\b{_DENIAL}\s+(?:\w+\s+){{0,3}}?(?:{words})\b", sentence, re.IGNORECASE):
                return tool_name
    return None


def summarize_entries(entries: dict[str, list[dict]], labels: dict[str, str]) -> str:
    """'Emails: a@x.com, b@y.com (primary); Phones: 555 (Office), 556 (Home, primary)'
    for fields with more than one entry."""
    parts = []
    for name, items in (entries or {}).items():
        if len(items) < 2:
            continue
        shown = []
        for e in items:
            tags = [t for t in (e.get("type"), "primary" if e.get("primary") else None) if t]
            shown.append(e["value"] + (f" ({', '.join(tags)})" if tags else ""))
        parts.append(f"{labels.get(name, name)}: {', '.join(shown)}")
    return "; ".join(parts)


def expected_entries(entries: dict[str, list[dict]], fields: list[dict]) -> dict[str, list[dict]]:
    """verify_record expectations for multi-entry fields (all entries)."""
    types = {f["name"]: f["type"] for f in fields}
    out: dict[str, list[dict]] = {}
    for name, items in (entries or {}).items():
        if not items:
            continue
        if types.get(name) == "email":
            out[f"{name}Data"] = [{"emailAddress": e["value"], "primary": bool(e.get("primary"))} for e in items]
        elif types.get(name) == "phone":
            out[f"{name}Data"] = [{"phoneNumber": e["value"], "type": e.get("type"),
                                   "primary": bool(e.get("primary"))} for e in items]
    return out


_DISCARD_Q = re.compile(r"Discard the unsaved [^?.!]{1,60}? and [^?.!]{1,80}\?", re.IGNORECASE)
_CREATE_Q = re.compile(r"A new [^?.!]{1,40}? is saved right away, even if you cancel the [^?.!]{1,40}? later\."
                       r" Create it\?", re.IGNORECASE)


def discard_question_in(reply: str) -> str | None:
    """An approval question the app requires in a reply, if Cedric asked one:
    "Discard the unsaved X and Y?" or "A new X is saved right away, even if you
    cancel the Y later. Create it?"."""
    for pattern in (_DISCARD_Q, _CREATE_Q):
        m = pattern.search(reply or "")
        if m:
            return m.group(0)
    return None


def create_question(noun: str, parent_noun: str) -> str:
    return f"A new {noun} is saved right away, even if you cancel the {parent_noun} later. Create it?"


def same_question(a: str | None, b: str | None) -> bool:
    norm = lambda q: " ".join(re.findall(r"[a-z0-9]+", (q or "").lower()))
    return bool(a and b) and norm(a) == norm(b)


# ------------------------------------------------- per-link values (columns) ----
# A contact's Accounts can carry values per linked account: a Title (role) and
# Inactive (isInactive). The map lists them as field["columns"].

_COLUMN_ALIASES = {"job title": "title", "position": "title", "role": "title", "active": "inactive",
                   "not active": "inactive", "no longer there": "inactive"}


def resolve_column(field: dict, spoken: str) -> dict | None:
    """The column of a linkMultiple field named by its name, label or a spoken alias."""
    s = re.sub(r"\s+", " ", str(spoken or "")).strip().lower()
    s = _COLUMN_ALIASES.get(s, s)
    for c in field.get("columns") or []:
        if s in (c["name"].lower(), c["label"].lower()):
            return c
    return None


_TRUE = {"true", "yes", "on", "1", "inactive", "set", "mark", "checked"}
_FALSE = {"false", "no", "off", "0", "active", "unset", "unmark", "unchecked", "clear"}


def parse_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    s = str(value or "").strip().lower()
    return True if s in _TRUE else False if s in _FALSE else None


def describe_link(row: dict, columns: list[dict]) -> str:
    """'AFP Supply (Title: Head of Sales, inactive)' / 'Janeville (no title, active)'."""
    parts = []
    for c in columns:
        v = row.get(c["name"])
        if c["type"] == "bool":
            parts.append(c["label"].lower() if v else f"not {c['label'].lower()}")
        else:
            parts.append(f"{c['label']}: {v}" if v else f"no {c['label'].lower()}")
    return f"{row['name']} ({', '.join(parts)})" if parts else row["name"]


def with_link_details(values: dict[str, Any], link_columns: dict[str, list[dict]],
                      fields: list[dict]) -> dict[str, Any]:
    """Form values where linkMultiple fields with columns list each link with its values."""
    out = dict(values)
    by = {f["name"]: f for f in fields}
    for name, rows in (link_columns or {}).items():
        f = by.get(name)
        if f and f.get("columns") and rows:
            out[name] = [describe_link(r, f["columns"]) for r in rows]
    return out


def expected_link_columns(link_columns: dict[str, list[dict]], fields: list[dict]) -> dict[str, dict]:
    """verify_record expectations: {"accountsColumns": {"AFP Supply": {"role": ..., "isInactive": ...}}}."""
    by = {f["name"]: f for f in fields}
    out: dict[str, dict] = {}
    for name, rows in (link_columns or {}).items():
        cols = [c["name"] for c in (by.get(name) or {}).get("columns") or []]
        if cols and rows:
            out[f"{name}Columns"] = {r["name"]: {c: r.get(c) for c in cols if c in r} for r in rows}
    return out


# ------------------------------------------------------------- tutor mode ----
# Tutorial mode (default): Cedric explains each step of a lesson. Quick mode:
# he just does things. The user switches with plain phrases, decided in code.

_QUICK = re.compile(
    r"\b(?:skip (?:the |all |your )?explanations?|skip explaining|just do it|no (?:more )?explanations?"
    r"|(?:stop|quit) explaining|don'?t explain|without (?:the )?explanations?|quick mode|less talk(?:ing)?"
    r"|no need to explain)\b", re.IGNORECASE)
_TUTOR = re.compile(
    r"\b(?:explain again|explain (?:it |things |the steps |each step )?(?:again|as you go)|start explaining"
    r"|keep explaining|explain (?:the|each) steps?|tutorial mode|teaching mode|teach me again"
    r"|explanations? (?:back )?on|go back to explaining)\b", re.IGNORECASE)


def mode_request(text: str) -> str | None:
    """'quick' / 'tutorial' if the user asks to switch, else None."""
    t = (text or "").replace("’", "'")
    if _TUTOR.search(t):
        return "tutorial"
    if _QUICK.search(t):
        return "quick"
    return None


_QUESTION_START = re.compile(
    r"^(?:(?:and|but|so|wait|hmm|um|uh|sorry|oh|actually)[\s,]+)*"
    r"(?:what|what's|whats|how|why|where|which|who|when|can|could|is|are|does|do|should|will|would|"
    r"tell me|explain|what if)\b", re.IGNORECASE)


def is_question(text: str) -> bool:
    """A question (to answer before going on with a lesson), not an answer."""
    t = (text or "").strip()
    if not t or is_clear_yes(t):
        return False
    return t.endswith("?") or bool(_QUESTION_START.match(t))


_ACCEPT = re.compile(r"^(?:yes|yeah|yep|sure|ok|okay|alright|all right|let'?s|go ahead|sounds good|please|"
                     r"great|good idea|why not)\b", re.IGNORECASE)
_DECLINE = re.compile(r"\b(?:no|not|don'?t|later|instead|rather|something else)\b", re.IGNORECASE)


def accepts_offer(text: str) -> bool:
    """'Yes, let's do that' to a proposed lesson (looser than a save yes)."""
    t = (text or "").strip().replace("’", "'")
    return is_clear_yes(t) or (bool(_ACCEPT.match(t)) and not _DECLINE.search(t))
