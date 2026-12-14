"""Pure-stdlib normalization, fingerprinting, read-only cron snapshot, and
phantom-schedule claim detection for hermes-lookout.

Zero imports of private Hermes core modules: ``cron/jobs.json`` is only read
with plain ``json.loads`` (never locked, never written).
"""

from __future__ import annotations

from difflib import SequenceMatcher
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Mapping, Optional

_WS_RE = re.compile(r"\s+")
_ISO_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[T\s]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?\b")
_DATE_DE_RE = re.compile(r"\b\d{1,2}\.\d{1,2}\.(?:\d{2,4})?\b")
_DATE_SLASH_RE = re.compile(r"\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b")
_CLOCK_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\s*(?:am|pm|uhr)?\b", re.IGNORECASE)
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_NUMBER_RE = re.compile(r"\b\d+(?:[.,]\d+)?\b")
_PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)

# Interval canonicalization: "every 24h" == "every 1d" == "every 1440m"
_EVERY_RE = re.compile(
    r"^(?:every\s+)?(\d+)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days|w|wk|wks|week|weeks)$",
    re.IGNORECASE,
)
_UNIT_TO_SECONDS = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400,
    "w": 604800, "wk": 604800, "wks": 604800, "week": 604800, "weeks": 604800,
}

# Positive claim patterns: assistant asserts it ALREADY created/scheduled a job or reminder.
_IN_SENTENCE = r"(?:\d\.|[^.!?\n])"
_PHANTOM_CLAIM_PATTERNS = (
    # German
    re.compile(
        rf"\b(?:ich\s+habe|hab(?:e)?\s+ich|wurde(?:n)?|ist)\b{_IN_SENTENCE}{{0,80}}"
        rf"\b(?:erinnerung|reminder|cron(?:-?job)?|zeitplan|wecker|aufgabe|benachrichtigung|überwachung|watcher)\b{_IN_SENTENCE}{{0,60}}"
        r"\b(?:angelegt|eingerichtet|erstellt|geplant|gespeichert|aktiviert|eingestellt|gesetzt)\b",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b(?:erinnerung|cron(?:-?job)?|reminder|benachrichtigung|watcher)\b{_IN_SENTENCE}{{0,50}}"
        r"\b(?:wurde|ist)\s+(?:angelegt|eingerichtet|erstellt|geplant|gespeichert|aktiviert|gesetzt)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bich\s+(?:erinnere|melde)\s+(?:dich|mich)\s+(?:dann\s+)?(?:pünktlich|rechtzeitig|morgen|um\s+\d|am\s+\d|in\s+\d)\b",
        re.IGNORECASE,
    ),
    # English
    re.compile(
        rf"\b(?:i(?:'ve|\s+have)|it(?:'s|\s+has\s+been)|job\s+has\s+been|reminder\s+has\s+been)\b{_IN_SENTENCE}{{0,60}}"
        rf"\b(?:scheduled|set\s+up|created|saved|configured)\b{_IN_SENTENCE}{{0,60}}"
        r"\b(?:reminder|cron(?:\s+job)?|job|alert|watcher|check-?in|follow-?up)\b",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b(?:reminder|cron(?:\s+job)?|scheduled\s+job|alert|watcher)\b{_IN_SENTENCE}{{0,40}}"
        r"\b(?:is|has\s+been)\s+(?:set|scheduled|created|saved|active)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bi(?:'ll|\s+will)\s+(?:remind|ping|notify)\s+you\s+(?:at\s+\d|tomorrow|on\s+(?:mon|tue|wed|thu|fri|sat|sun)|in\s+\d)\b",
        re.IGNORECASE,
    ),
)

# Negations / conditional offers that must NOT trigger the phantom-claim guard.
_PHANTOM_NEGATION_PATTERNS = (
    re.compile(r"\b(?:soll\s+ich|möchtest\s+du|willst\s+du|kann\s+ich|würde\s+ich|könnte\s+ich)\b", re.IGNORECASE),
    re.compile(r"\b(?:nicht\s+(?:angelegt|erstellt|geplant|eingerichtet|gespeichert)|kein(?:e|en)?\s+(?:erinnerung|cron|job)\s+(?:angelegt|erstellt|geplant))\b", re.IGNORECASE),
    re.compile(r"\b(?:konnte\s+nicht|fehlgeschlagen|abgelehnt|bereits\s+vorhanden|schon\s+vorhanden)\b", re.IGNORECASE),
    re.compile(r"\b(?:would\s+you\s+like\s+me\s+to|should\s+i|want\s+me\s+to|i\s+can\s+schedule|i\s+could\s+set)\b", re.IGNORECASE),
    re.compile(r"\b(?:did\s+not\s+schedule|didn't\s+schedule|haven't\s+scheduled|not\s+scheduled|no\s+job\s+was\s+created|failed\s+to\s+schedule|already\s+exists)\b", re.IGNORECASE),
)

# Dangling schedule announcements where a model stops before emitting the tool call,
# e.g. "Jetzt der Cron-Job mit Monitor-Gate:" or "Now creating the cron job:".
_DANGLING_SCHEDULE_PATTERNS = (
    # German
    re.compile(
        r"\b(?:jetzt|nun|als\s+nächstes)\b[^.!?\n]{0,60}"
        r"\b(?:cron(?:-?job)?|erinnerung|reminder|watcher|überwachung|monitor-?gate)\b[^.!?\n]{0,50}:\s*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bich\s+(?:lege|richte|erstelle|plane)\s+(?:jetzt|nun|gleich)\b[^.!?\n]{0,60}"
        r"\b(?:cron(?:-?job)?|erinnerung|reminder|watcher|job)\b[^.!?\n]{0,40}[:.]\s*$",
        re.IGNORECASE,
    ),
    # English
    re.compile(
        r"\b(?:now|next)\b[^.!?\n]{0,40}"
        r"\b(?:creating|scheduling|setting\s+up|registering|the)\b[^.!?\n]{0,50}"
        r"\b(?:cron(?:\s*job)?|reminder|watcher|scheduled\s+job|monitor)\b[^.!?\n]{0,40}:\s*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bi(?:'ll|\s+will|\s+am\s+going\s+to)\s+(?:now\s+)?(?:create|schedule|set\s+up)\b[^.!?\n]{0,50}"
        r"\b(?:cron(?:\s*job)?|reminder|watcher|scheduled\s+job)\b[^.!?\n]{0,40}:\s*$",
        re.IGNORECASE,
    ),
)

_SILENT_MARKER_RE = re.compile(r"^\s*\[?\s*SILENT\s*\]?\s*$", re.IGNORECASE)
_FAILURE_MARKER_RE = re.compile(r"\[CRON_FAILURE\]", re.IGNORECASE)

_MONTH_NAME_MAP: dict[str, int] = {
    "jan": 1, "januar": 1, "january": 1,
    "feb": 2, "februar": 2, "february": 2,
    "mär": 3, "maerz": 3, "märz": 3, "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "mai": 5, "may": 5,
    "jun": 6, "juni": 6, "june": 6,
    "jul": 7, "juli": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "okt": 10, "oktober": 10, "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dez": 12, "dezember": 12, "dec": 12, "december": 12,
}
_MONTH_NAMES_ALT = "|".join(sorted(_MONTH_NAME_MAP.keys(), key=len, reverse=True))

_CANON_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_CANON_DOT_DATE_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(?:(\d{2,4})\b)?")
_CANON_SLASH_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b")
_CANON_DMY_WORD_RE = re.compile(
    rf"\b(\d{{1,2}})\.?\s+({_MONTH_NAMES_ALT})\.?(?:\s+(\d{{4}}))?\b",
    re.IGNORECASE,
)
_CANON_MDY_WORD_RE = re.compile(
    rf"\b({_MONTH_NAMES_ALT})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(\d{{4}}))?\b",
    re.IGNORECASE,
)
_CANON_CLOCK_RE = re.compile(
    r"\b(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm|uhr)\b|\b(\d{1,2}):(\d{2})\b",
    re.IGNORECASE,
)

_FENCED_CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```", re.MULTILINE)
_FORWARDED_HEADER_RE = re.compile(
    r"^\s*(?:-{2,}\s*(?:forwarded\s+message|original\s+message|ursprüngliche\s+nachricht|weitergeleitete\s+nachricht)\s*-{0,}"
    r"|begin\s+forwarded\s+message\s*:"
    r"|forwarded\s+message\s*:"
    r"|weitergeleitete\s+nachricht\s*:?)\s*$",
    re.IGNORECASE,
)
_QUOTE_ATTRIBUTION_RE = re.compile(
    r"^\s*(?:on\s+.{4,80}\s+wrote\s*:|am\s+.{4,80}\s+schrieb\s+.{1,60}\s*:)\s*$",
    re.IGNORECASE,
)


def _expand_year(raw_year: Optional[str]) -> Optional[str]:
    if not raw_year:
        return None
    y = raw_year.strip()
    if len(y) == 4 and y.isdigit():
        return y
    if len(y) == 2 and y.isdigit():
        return f"20{y}"
    return None


def extract_canonical_date_markers(text: str) -> tuple[frozenset[str], frozenset[str]]:
    """Extract canonical date/time tokens so cross-format dates compare identically.

    Returns ``(markers, explicit_years)`` where ``markers`` contains entries like
    ``"d:12-12"`` or ``"t:09:30"`` and ``explicit_years`` contains 4-digit years
    when explicitly written (e.g. ``{"2026"}``). This allows ``"12.12."`` to match
    ``"2026-12-12"`` and ``"12. Dez"`` while keeping ``"2026-12-12"`` distinct from
    ``"2027-12-12"`` and ``"29. Dez."`` distinct from ``"4. Jan."``.
    """
    if not text:
        return frozenset(), frozenset()

    markers: set[str] = set()
    years: set[str] = set()
    consumed_spans: list[tuple[int, int]] = []

    def _overlaps(start: int, end: int) -> bool:
        return any(not (end <= s or start >= e) for s, e in consumed_spans)

    def _add_date(month: int, day: int, year_raw: Optional[str], span: tuple[int, int]) -> None:
        if 1 <= month <= 12 and 1 <= day <= 31:
            markers.add(f"d:{month:02d}-{day:02d}")
            yr = _expand_year(year_raw)
            if yr:
                years.add(yr)
            consumed_spans.append(span)

    for m in _CANON_ISO_DATE_RE.finditer(text):
        _add_date(int(m.group(2)), int(m.group(3)), m.group(1), m.span())

    for m in _CANON_DOT_DATE_RE.finditer(text):
        if _overlaps(*m.span()):
            continue
        _add_date(int(m.group(2)), int(m.group(1)), m.group(3), m.span())

    for m in _CANON_SLASH_DATE_RE.finditer(text):
        if _overlaps(*m.span()):
            continue
        a, b = int(m.group(1)), int(m.group(2))
        if b > 12 and 1 <= a <= 12 and b <= 31:
            # Unambiguous MM/DD (e.g. 12/29)
            _add_date(a, b, m.group(3), m.span())
        else:
            # European / international DD/MM default (e.g. 03/01 -> Jan 3, 29/12 -> Dec 29)
            _add_date(b, a, m.group(3), m.span())

    for m in _CANON_DMY_WORD_RE.finditer(text):
        if _overlaps(*m.span()):
            continue
        month = _MONTH_NAME_MAP.get(m.group(2).lower())
        if month:
            _add_date(month, int(m.group(1)), m.group(3), m.span())

    for m in _CANON_MDY_WORD_RE.finditer(text):
        if _overlaps(*m.span()):
            continue
        month = _MONTH_NAME_MAP.get(m.group(1).lower())
        if month:
            _add_date(month, int(m.group(2)), m.group(3), m.span())

    for m in _CANON_CLOCK_RE.finditer(text):
        if _overlaps(*m.span()):
            continue
        if m.group(4) is not None:
            hh, mm = int(m.group(4)), int(m.group(5))
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                markers.add(f"t:{hh:02d}:{mm:02d}")
        else:
            hh = int(m.group(1))
            mm = int(m.group(2)) if m.group(2) is not None else 0
            mer = (m.group(3) or "").lower()
            if mer == "am":
                if 1 <= hh <= 12 and 0 <= mm <= 59:
                    hh = 0 if hh == 12 else hh
                    markers.add(f"t:{hh:02d}:{mm:02d}")
            elif mer == "pm":
                if 1 <= hh <= 12 and 0 <= mm <= 59:
                    hh = hh if hh == 12 else hh + 12
                    markers.add(f"t:{hh:02d}:{mm:02d}")
            elif mer == "uhr":
                if 0 <= hh <= 23 and 0 <= mm <= 59:
                    markers.add(f"t:{hh:02d}:{mm:02d}")

    return frozenset(markers), frozenset(years)


def date_markers_conflict(
    a: tuple[frozenset[str], frozenset[str]],
    b: tuple[frozenset[str], frozenset[str]],
) -> bool:
    """Return True when both texts carry explicit date/time markers that represent distinct events."""
    a_markers, a_years = a
    b_markers, b_years = b
    if not a_markers or not b_markers:
        return False
    if a_markers != b_markers:
        return True
    if a_years and b_years and a_years != b_years:
        return True
    return False


def strip_quoted_and_forwarded_text(text: str) -> str:
    """Strip quoted email lines, forwarded message bodies, and fenced code blocks.

    Keeps only the user's own authored prose so dates or deadlines pasted from
    forwarded emails, quotes, or code snippets do not create false radar proposals.
    """
    if not text:
        return ""
    cleaned = _FENCED_CODE_BLOCK_RE.sub("\n", text)
    kept: list[str] = []
    lines = cleaned.splitlines()
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if _FORWARDED_HEADER_RE.match(line):
            break
        if _QUOTE_ATTRIBUTION_RE.match(line):
            # Stop at quote attribution when followed by quoted or non-empty forwarded lines
            rest = [l.strip() for l in lines[idx + 1 :] if l.strip()]
            if rest and (rest[0].startswith(">") or len(rest) >= 1):
                break
        if stripped.startswith(">"):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def normalize_text(text: str, *, strip_numbers: bool = True) -> str:
    """Normalize text for stable similarity and repeat comparisons."""
    if not text:
        return ""
    out = text.lower().strip()
    if strip_numbers:
        out = _UUID_RE.sub(" ", out)
        out = _ISO_TS_RE.sub(" ", out)
        out = _DATE_DE_RE.sub(" ", out)
        out = _DATE_SLASH_RE.sub(" ", out)
        out = _CLOCK_RE.sub(" ", out)
        out = _NUMBER_RE.sub(" ", out)
    out = _PUNCT_RE.sub(" ", out)
    out = _WS_RE.sub(" ", out).strip()
    return out


def fingerprint_text(text: str, *, strip_numbers: bool = True) -> str:
    """Return a SHA-256 hex digest of normalized text."""
    norm = normalize_text(text, strip_numbers=strip_numbers)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def canonicalize_schedule(schedule: Any) -> str:
    """Normalize schedule strings or dict records into a comparable canonical key."""
    if isinstance(schedule, Mapping):
        kind = str(schedule.get("kind") or "").lower().strip()
        if kind == "interval":
            minutes = schedule.get("minutes")
            if isinstance(minutes, (int, float)) and minutes > 0:
                return f"interval:{int(round(minutes * 60))}s"
        if kind == "cron" and schedule.get("expr"):
            return "cron:" + _WS_RE.sub(" ", str(schedule["expr"]).strip())
        if kind == "once" and schedule.get("run_at"):
            return "once:" + str(schedule["run_at"]).strip()
        display = schedule.get("display")
        if display:
            return canonicalize_schedule(str(display))
        return ""

    if not isinstance(schedule, str):
        return ""
    text = _WS_RE.sub(" ", schedule.strip().lower())
    if not text:
        return ""
    m = _EVERY_RE.match(text)
    if m:
        amount = int(m.group(1))
        unit = m.group(2).lower()
        seconds = amount * _UNIT_TO_SECONDS[unit]
        return f"interval:{seconds}s"
    parts = text.split(" ")
    if len(parts) == 5:
        return "cron:" + " ".join(parts)
    if text.startswith("in "):
        return "relative:" + text[3:].strip()
    return text


_STOPWORDS = frozenset({
    # German
    "der", "die", "das", "den", "dem", "des", "ein", "eine", "einen", "einem", "einer",
    "und", "oder", "aber", "nicht", "kein", "keine", "mit", "von", "für", "auf", "aus",
    "bei", "nach", "vor", "über", "unter", "durch", "zum", "zur", "vom", "beim", "ins",
    "ist", "sind", "war", "wird", "werden", "hat", "haben", "kann", "soll", "muss", "bitte",
    "ich", "mir", "mich", "dir", "dich", "wir", "uns", "sie", "ihr", "als", "auch", "noch",
    "nur", "sehr", "mehr", "immer", "jeden", "jede", "jedes", "heute", "morgen", "jetzt",
    "dann", "wenn", "dass", "hier", "dort", "mal", "schon", "wieder", "neu", "neue", "neuen",
    # English
    "the", "and", "for", "with", "from", "that", "this", "have", "has", "was", "were",
    "are", "not", "but", "you", "your", "our", "their", "will", "can", "should", "must",
    "every", "each", "check", "job", "cron", "only", "when", "about", "into", "new",
    "script", "agent", "prompt", "reminder", "remind", "still", "silent", "none",
})


_ENTITY_ANCHOR_RE = re.compile(
    r"(?:#\d{3,}|[a-z0-9_.-]+/[a-z0-9_.-]+|[a-z0-9]+-[a-z0-9-]+)",
    re.IGNORECASE,
)
_EMAIL_ADDR_RE = re.compile(r"\b[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}\b", re.IGNORECASE)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_ISO_DATE_ANCHOR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_GENERIC_ANCHORS = frozenset({
    "api/voice", "e-mail", "no-reply", "noreply", "follow-up", "t-online",
    "auto-resolve", "check-in", "one-shot", "read-only", "re-run", "built-in",
    "real-time", "opt-in", "non-high", "no-agent", "zero-token", "low-yield",
    "co-op", "sign-in", "log-in", "opt-out", "self-silent", "multi-profile",
})

# Generic plugin/transport/template vocabulary that must never cause unrelated
# proposals (e.g. two different IMAP emails) to match in decline memory.
_DECLINE_BOILERPLATE_WORDS = frozenset({
    "mail", "email", "unread", "left", "via", "imap", "himalaya", "gog",
    "header", "headers", "triage", "important", "vip", "ai", "ungelesen",
    "ungelesene", "belassen", "upcoming", "event", "events", "calendar",
    "kalender", "overdue", "active", "task", "tasks", "aufgabe", "aufgaben",
    "due", "fällig", "source", "degraded", "failed", "failure", "streak",
    "ungated", "watcher", "broadcast", "delivery", "deliver", "open", "item",
    "voice", "api", "chat", "com", "org", "net", "gmail", "googlemail",
    "gmx", "web", "icloud", "outlook", "yahoo", "online", "wichtige",
    "wichtiger", "überfällige", "überfälliger", "fehlgeschlagener",
    "abgleich", "check", "soon", "bald", "without", "ohne", "possible",
    "schedule", "conflict", "overlap", "tight", "buffer", "low", "yield",
    # Calendar/invitation template words, months, weekdays & timezones (never distinctive decline topics)
    "einladung", "invitation", "aktualisierte", "geänderte", "updated",
    "wöchentlich", "monatlich", "täglich", "weekly", "monthly", "daily",
    "deutet", "deinem", "deinen", "hin", "von", "bis", "uhr",
    "mez", "mesz", "cet", "cest", "utc", "gmt", "est", "edt", "pst", "pdt",
    "jan", "januar", "january", "feb", "februar", "february", "mär", "märz",
    "mar", "march", "apr", "april", "mai", "may", "jun", "juni", "june",
    "jul", "juli", "july", "aug", "august", "sep", "sept", "september",
    "okt", "oktober", "oct", "october", "nov", "november", "dez", "dezember",
    "dec", "december",
    "mon", "tue", "wed", "thu", "fri", "sat", "sun", "die", "mit", "don", "fre", "sam", "son",
    "montag", "dienstag", "mittwoch", "donnerstag", "freitag", "samstag", "sonntag",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
})

_DECLINE_BOILERPLATE_PHRASES = (
    re.compile(r"\(ai\s+header\s+triage[^)]*\)", re.IGNORECASE),
    re.compile(r"\(via\s+(?:imap|himalaya|gog)[^)]*\)", re.IGNORECASE),
    re.compile(r"\b(?:unread\s+email\s+from|ungelesene\s+mail\s+von)\b.*", re.IGNORECASE),
    re.compile(r"\b(?:ai\s+header\s+triage\s+via\s+(?:imap|himalaya|gog)|via\s+(?:imap|himalaya|gog)\s+(?:left\s+unread|ungelesen\s+belassen))\b", re.IGNORECASE),
    re.compile(r"\b(?:active\s+task\s+in|aktive\s+aufgabe\s+in)\b.*", re.IGNORECASE),
    re.compile(r"\b(?:matches\s+your\s+watch\s+item)\b.*", re.IGNORECASE),
    re.compile(r"\b(?:watch\s+match|ai\s+triage\s+mail|vip[\s-]mail|important\s+mail|wichtige\s+mail|mail\s*(?:↔\s*)?(?:calendar\s+check|kalender\s+abgleich)|upcoming\s+event\s+soon|wichtiger\s+termin\s+bald|schedule\s+overlap|termin-überschneidung|tight\s+schedule\s+buffer|knapper\s+termin-puffer|open\s+item\s+from\s+(?:chat|api/voice)|offener\s+punkt\s+aus\s+chat|overdue\s+task|überfällige\s+aufgabe|aufgabe\s+überfällig|upcoming\s+task\s+without\s+reminder|aufgabe\s+bald\s+fällig|possible\s+schedule\s+conflict|aufgaben-konflikt|overdue\s+cron\s+job|überfälliger\s+cronjob|failed\s+cron\s+job|fehlgeschlagener\s+cronjob|low-yield\s+cron\s+job|ungated\s+agent\s+watcher|broadcast\s+delivery(?:\s*\(?`?deliver:?\s*all`?\)?)?|source\s+degraded)\s*:?", re.IGNORECASE),
)


def strip_proposal_boilerplate(text: str) -> str:
    """Strip recurring plugin prefixes, sender/transport boilerplate, URLs, and email addresses."""
    if not text:
        return ""
    out = text.strip()
    if out.startswith("[") and "]" in out[:32]:
        after = out.split("]", 1)[1].strip()
        if after:
            out = after
    out = _URL_RE.sub(" ", out)
    out = _EMAIL_ADDR_RE.sub(" ", out)
    for pat in _DECLINE_BOILERPLATE_PHRASES:
        out = pat.sub(" ", out)
    return _WS_RE.sub(" ", out).strip()


def decline_topic_tokens(text: str) -> set[str]:
    """Meaningful topic tokens for decline matching, stripped of plugin/transport boilerplate."""
    cleaned = strip_proposal_boilerplate(text)
    norm = normalize_text(cleaned, strip_numbers=True)
    return {
        _stem_token(tok)
        for tok in norm.split()
        if len(tok) >= 3 and tok not in _STOPWORDS and tok not in _DECLINE_BOILERPLATE_WORDS
    }


def extract_entity_anchors(text: str) -> set[str]:
    """Extract high-specificity anchors (issue IDs like ``#158538``, ``owner/repo``, hyphenated slugs)."""
    if not text:
        return set()
    cleaned = _URL_RE.sub(" ", _EMAIL_ADDR_RE.sub(" ", text))
    anchors: set[str] = set()
    for m in _ENTITY_ANCHOR_RE.finditer(cleaned):
        val = m.group(0).lower()
        if len(val) < 4:
            continue
        if _ISO_DATE_ANCHOR_RE.match(val) or val in _GENERIC_ANCHORS:
            continue
        if val.startswith(("http", "www.")) or "/" in val and val.split("/", 1)[0] in {"api", "text", "image", "application"}:
            continue
        anchors.add(val)
    return anchors


def _stem_token(tok: str) -> str:
    """Lightweight prefix stemmer for German/English inflections (e.g. kindern->kinder, kommentare->komment)."""
    return tok[:6] if len(tok) > 6 else tok


def meaningful_tokens(text: str) -> set[str]:
    """Extract normalized, lightly stemmed non-stopword tokens of length >= 3."""
    norm = normalize_text(text, strip_numbers=True)
    return {_stem_token(tok) for tok in norm.split() if len(tok) >= 3 and tok not in _STOPWORDS}


def shared_meaningful_token_count(a: str, b: str) -> int:
    return len(meaningful_tokens(a) & meaningful_tokens(b))


def token_overlap_score(a: str, b: str) -> float:
    """Overlap coefficient ``|A ∩ B| / min(|A|, |B|)`` over meaningful tokens.

    Robust when one description is short (e.g. a title + script name) and the other
    is a long multi-sentence job prompt. Requires at least 3 meaningful tokens on both
    sides to prevent spurious short matches.
    """
    ta = meaningful_tokens(a)
    tb = meaningful_tokens(b)
    denom = min(len(ta), len(tb))
    if denom < 3:
        return 0.0
    return len(ta & tb) / denom


def text_similarity(a: str, b: str) -> float:
    """Compute a bounded token/sequence similarity score in ``[0.0, 1.0]``."""
    na = normalize_text(a, strip_numbers=True)
    nb = normalize_text(b, strip_numbers=True)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    # Combine character sequence ratio and Jaccard token overlap for robust short-text matching.
    seq_ratio = SequenceMatcher(None, na, nb).ratio()
    ta = set(na.split())
    tb = set(nb.split())
    union = ta | tb
    jaccard = (len(ta & tb) / len(union)) if union else 0.0
    return max(seq_ratio, 0.5 * seq_ratio + 0.5 * jaccard)


def is_silent_response(text: str) -> bool:
    return bool(text and _SILENT_MARKER_RE.match(text))


def is_failure_response(text: str) -> bool:
    return bool(text and _FAILURE_MARKER_RE.search(text))


def detect_phantom_schedule_claim(text: str) -> Optional[str]:
    """Return the matched sentence if *text* asserts a scheduled job was created.

    Explicitly ignores conditional offers ("Soll ich …?", "Would you like me to …?")
    and negative statements ("nicht angelegt", "did not schedule").
    """
    if not text or len(text.strip()) < 12:
        return None
    # Inspect sentence-by-sentence without splitting on German date ordinals like "12. Mai" or "12.12.".
    sentences = re.split(r"(?<!\b\d\.)(?<!\b\d\d\.)(?<=[.!?])\s+|\n+", text.strip())
    for sentence in sentences:
        s = sentence.strip()
        if not s or s.endswith("?"):
            continue
        if any(neg.search(s) for neg in _PHANTOM_NEGATION_PATTERNS):
            continue
        for pat in _PHANTOM_CLAIM_PATTERNS:
            if pat.search(s):
                return s[:180]
    return None


def detect_dangling_schedule_announcement(text: str) -> Optional[str]:
    """Return the trailing sentence if *text* announces a cron/reminder tool call that never ran.

    Inspects only the final non-empty sentence so mid-reply headings never false-positive.
    """
    if not text or len(text.strip()) < 10:
        return None
    sentences = [s.strip() for s in re.split(r"(?<!\b\d\.)(?<!\b\d\d\.)(?<=[.!?])\s+|\n+", text.strip()) if s.strip()]
    if not sentences:
        return None
    last = sentences[-1]
    if last.endswith("?"):
        return None
    if any(neg.search(last) for neg in _PHANTOM_NEGATION_PATTERNS):
        return None
    for pat in _DANGLING_SCHEDULE_PATTERNS:
        if pat.search(last):
            return last[:180]
    return None


def format_preview_snippet(text: str, *, max_len: int = 160) -> str:
    """Collapse whitespace and cleanly truncate with a single ellipsis (never ``....``)."""
    clean = _WS_RE.sub(" ", (text or "").strip())
    if not clean:
        return ""
    if len(clean) <= max_len:
        return clean
    trimmed = clean[:max_len].rstrip(" .,;:!?…")
    return f"{trimmed}…"


def read_cron_jobs_snapshot(hermes_home: Path) -> list[dict[str, Any]]:
    """Read ``<HERMES_HOME>/cron/jobs.json`` strictly read-only. Never locks or writes."""
    jobs_path = hermes_home / "cron" / "jobs.json"
    try:
        if not jobs_path.is_file():
            return []
        raw = json.loads(jobs_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    if isinstance(raw, list):
        return [j for j in raw if isinstance(j, dict)]
    if isinstance(raw, dict):
        items = raw.get("jobs")
        if isinstance(items, list):
            return [j for j in items if isinstance(j, dict)]
    return []


def is_oneshot_job_record(job: Mapping[str, Any]) -> bool:
    """Return True if a stored cron job record represents a one-shot job."""
    sched = job.get("schedule")
    if isinstance(sched, Mapping) and str(sched.get("kind") or "").lower() == "once":
        return True
    repeat = job.get("repeat")
    if isinstance(repeat, Mapping):
        if repeat.get("times") == 1:
            return True
    elif repeat == 1 or str(repeat or "").strip().lower() == "once":
        return True
    return False


# Defense-in-depth sensitive-content guard for automatic LLM context injection (H02/H03/M01).
# Protects banking/IBAN/credential/OTP-code/medical/diagnosis content even on legacy DB rows
# that predate the explicit ``sensitive`` flag.
_SENSITIVE_CONTENT_RE = re.compile(
    r"(?:\b(?:kontoauszug|finanzübersicht|kreditkarte|depotauszug|wertpapierabrechnung|"
    r"steuer-?id|steuerbescheid|gehaltsabrechnung|lohnabrechnung|pin-?brief|puk|tan-?brief|"
    r"bank\s+statement|credit\s+card|tax\s+return|payslip|pay\s+stub|iban|"
    r"passwort\s+zurücksetzen|password\s+reset|reset\s+(?:your\s+)?password|"
    r"recovery\s+key|wiederherstellungsschlüssel|api[\s_-]?key|access\s+token|"
    r"secret\s+key|private\s+key|seed\s+phrase|backup\s+codes?|"
    r"laborergebnis(?:se[n]?)?|laborbefund(?:e[n]?)?|arztbefund(?:e[n]?)?|"
    r"blutwerte[n]?|befundbericht(?:e[n]?)?|laborbericht(?:e[n]?)?|"
    r"diagnos(?:e[n]?|is|es)|krankschreibung|arbeitsunfähigkeit|"
    r"pathologie|biopsie|radiologie|mrt-?befund|ct-?befund|"
    r"lab\s+results?|test\s+results?|blood\s+test\s+results?|pathology\s+report|"
    r"medical\s+(?:record|diagnosis|results?)|clinical\s+results?|patient\s+portal|"
    r"prescription\s+ready|rezept\s+bereit)\b"
    r"|\b(?:login|log[\s-]?in|sign[\s-]?in|anmelde|zugangs|sicherheits|banking|card|karten|konto|einmal)[\s_-]?pin\b"
    r"|\bpin[\s_-]?(?:code|brief|nummer)\b"
    r"|\b(?:otp|totp|hotp|(?:photo|push|sms-?|m)?tan|passcode|pin)\b[\s:=\-\u2013\u2014#]{0,8}\b\d{4,8}\b"
    r"|\b(?:verification|security|login|log[\s-]?in|sign[\s-]?in|auth(?:entication)?|confirmation|one[\s-]?time|single[\s-]?use|2fa|mfa|sms|bestätigungs|sicherheits|anmelde|verifizierungs|einmal|zugangs|freischalt)[\s-]*(?:code|passcode|pin|token)\b[^\n]{0,24}\b\d{4,8}\b"
    r"|\b(?:your|ihr|dein)\s+(?:(?:verification|security|login|log[\s-]?in|sign[\s-]?in|auth(?:entication)?|confirmation|one[\s-]?time|single[\s-]?use|2fa|mfa|sms|bestätigungs|sicherheits|anmelde|verifizierungs|einmal|zugangs|freischalt)[\s-]*)?(?:otp|totp|hotp|(?:photo|push|sms-?|m)?tan|code|pin|passcode)\s*(?:is|ist|lautet|:)\s*\d{4,8}\b"
    r"|\b\d{4,8}\b\s+(?:is\s+(?:your|the)|ist\s+(?:ihr|dein|der))\s+(?:(?:verification|security|login|log[\s-]?in|sign[\s-]?in|auth(?:entication)?|confirmation|one[\s-]?time|single[\s-]?use|2fa|mfa|sms|bestätigungs|sicherheits|anmelde|verifizierungs|einmal|zugangs|freischalt)[\s-]*)?(?:otp|totp|hotp|(?:photo|push|sms-?|m)?tan|code|pin|passcode)\b"
    r"|\b\d{4,8}\b[\s:\-\u2013\u2014]+(?:(?:your|ihr|dein)\s+)?(?:(?:verification|security|login|log[\s-]?in|sign[\s-]?in|auth(?:entication)?|confirmation|one[\s-]?time|single[\s-]?use|2fa|mfa|sms|bestätigungs|sicherheits|anmelde|verifizierungs|einmal|zugangs|freischalt)[\s-]*(?:code|passcode|pin|token)|(?:otp|totp|hotp|(?:photo|push|sms-?|m)?tan|passcode))\b"
    r"|\b(?:code|pin|passcode)\s+(?:zur|zum|für|for|to)\s+(?:bestätigung|anmeldung|anmelden|verifizierung|freischaltung|login|log[\s-]?in|sign[\s-]?in|verification|authentication|2fa|mfa)\b[^\n]{0,20}\b\d{4,8}\b"
    r"|\bDE\d{2}(?:[\s-]?\d{4}){3,4}(?:[\s-]?\d{2})?\b"
    r"|\b(?:AT|CH|FR|NL|ES|IT|BE|LU)\d{2}(?:[\s-]?\d{4}){3,5}(?:[\s-]?\d{1,4})?\b"
    r"|\b(?:\d{4}[-\s]){3}\d{4}\b)",
    re.IGNORECASE,
)

# Generic redaction placeholder strings emitted for sensitive findings (R04).
# Must NEVER participate in semantic decline matching across independent sensitive items.
_REDACTED_PLACEHOLDER_RE = re.compile(
    r"(?:sensitive\s+email\b|view\s+locally\s+in\s+/comms\s+inbox|withheld\s+from\s+automatic"
    r"|sensitive\s+\w+\s+finding\b|details\s+kept\s+local|\[sensitive\b"
    r"|exact\s+match\s+only)",
    re.IGNORECASE,
)


def is_redacted_placeholder_text(text: str) -> bool:
    """Return True when *text* is a generic sensitive-content redaction placeholder (R04)."""
    if not text:
        return False
    return bool(_REDACTED_PLACEHOLDER_RE.search(str(text)))


def is_sensitive_text(text: str) -> bool:
    """Return True if *text* contains sensitive banking, medical, credential, or inline code content."""
    if not text:
        return False
    return bool(_SENSITIVE_CONTENT_RE.search(str(text)))


def is_sensitive_proposal(proposal: Mapping[str, Any]) -> bool:
    """Return True if *proposal* is marked sensitive or matches sensitive header/body patterns."""
    if bool(proposal.get("sensitive")):
        return True
    combined = " ".join(
        str(proposal.get(k) or "")
        for k in ("title", "reason", "suggested_action")
    )
    return is_sensitive_text(combined)


def redact_proposal_for_llm(proposal: Mapping[str, Any]) -> tuple[str, str, str, bool]:
    """Return ``(title, reason, suggested_action, was_redacted)`` safe for LLM context injection.

    Non-sensitive proposals are returned unchanged. Sensitive proposals never leak raw
    subjects, senders, account numbers, medical terms, or verification codes into model prompts.
    """
    if not is_sensitive_proposal(proposal):
        return (
            str(proposal.get("title") or ""),
            str(proposal.get("reason") or ""),
            str(proposal.get("suggested_action") or ""),
            False,
        )
    src = str(proposal.get("source") or "mail").strip() or "mail"
    return (
        f"[Sensitive {src} finding — details kept local]",
        "Contains sensitive content (banking/medical/credential/code); raw details withheld from model context. Inspect locally via /lookout inbox or your client.",
        "Review locally via /lookout inbox or your mail client.",
        True,
    )
