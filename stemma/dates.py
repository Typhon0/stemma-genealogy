"""GEDCOM and French Republican calendar date handling."""

from __future__ import annotations

import calendar
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal

DatePart = tuple[int, int | None, int | None]
Precision = Literal["exact", "approx", "before", "after", "between", "period", "unknown"]
_MONTHS = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}


@dataclass(frozen=True)
class GedcomDate:
    """A parsed GEDCOM date with explicit lower and upper bounds.

    ``start`` and ``end`` retain the precision of the source (unknown month or
    day is ``None``).  They are not silently filled in for biological audits;
    use :func:`date_bounds` when calendar-day comparisons are needed.
    ``ambiguous`` flags numeric ``DD/MM/YYYY`` dates where both day and month
    are <= 12 (the FR/BE/NL convention parses day-first, but the value could
    be month-first).
    """

    raw: str
    precision: Precision = "unknown"
    start: DatePart | None = None
    end: DatePart | None = None
    qualifier: str | None = None
    ambiguous: bool = False


def _part(year: int, month: int | None = None, day: int | None = None) -> DatePart:
    if not 1 <= year <= 9999:
        raise ValueError(f"Year outside supported range: {year}")
    if month is not None and not 1 <= month <= 12:
        raise ValueError(f"Invalid month: {month}")
    if day is not None:
        if month is None:
            raise ValueError("A day requires a month")
        if not 1 <= day <= calendar.monthrange(year, month)[1]:
            raise ValueError(f"Invalid day: {day} {month} {year}")
    return year, month, day


def _parse_simple(raw: str) -> DatePart:
    value = raw.strip().upper().replace(".", "")
    if not value:
        raise ValueError("Empty date")
    if re.fullmatch(r"\d{4}", value):
        return _part(int(value))
    match = re.fullmatch(r"([A-Z]{3})\s+(\d{4})", value)
    if match and match.group(1) in _MONTHS:
        return _part(int(match.group(2)), _MONTHS[match.group(1)])
    match = re.fullmatch(r"(\d{1,2})\s+([A-Z]{3})\s+(\d{4})", value)
    if match and match.group(2) in _MONTHS:
        return _part(int(match.group(3)), _MONTHS[match.group(2)], int(match.group(1)))
    # ISO and common numeric forms are accepted as a convenience at API edges.
    match = re.fullmatch(r"(\d{4})-(\d{1,2})(?:-(\d{1,2}))?", value)
    if match:
        day = int(match.group(3)) if match.group(3) else None
        return _part(int(match.group(1)), int(match.group(2)), day)
    match = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", value)
    if match:
        return _part(int(match.group(3)), int(match.group(2)), int(match.group(1)))
    raise ValueError(f"Unsupported GEDCOM date: {raw}")


def _parse_gedcom_date(raw: str | None) -> GedcomDate:
    """Parse the GEDCOM 5.5.1 date forms used by Stemma.

    ``BET`` and ``FROM`` retain both endpoints.  ``BEF`` has only an upper
    bound and ``AFT`` only a lower bound; ``ABT``, ``EST`` and ``CAL`` retain
    their qualifier and are marked ``approx`` rather than treated as exact.
    """

    if raw is None or not str(raw).strip():
        return GedcomDate(raw="", precision="unknown")
    text = str(raw).strip()
    upper = text.upper()
    if upper in {"", "UNKNOWN", "?"}:
        return GedcomDate(raw=text, precision="unknown")
    qualifier_match = re.match(r"^(ABT|EST|CAL)\s+(.+)$", upper)
    if qualifier_match:
        qualifier = qualifier_match.group(1)
        start = _parse_simple(qualifier_match.group(2))
        return GedcomDate(text, "approx", start, start, qualifier)
    match = re.match(r"^BEF\s+(.+)$", upper)
    if match:
        return GedcomDate(text, "before", None, _parse_simple(match.group(1)), "BEF")
    match = re.match(r"^AFT\s+(.+)$", upper)
    if match:
        return GedcomDate(text, "after", _parse_simple(match.group(1)), None, "AFT")
    match = re.match(r"^BET\s+(.+?)\s+AND\s+(.+)$", upper)
    if match:
        start = _parse_simple(match.group(1))
        end = _parse_simple(match.group(2))
        if _day_lower(start) > _day_upper(end):
            # Inverted range (e.g. BET 1850 AND 1840): refuse to guess.
            return GedcomDate(text, "unknown", None, None, "unparsed")
        return GedcomDate(
            text,
            "between",
            start,
            end,
            "BET",
        )
    match = re.match(r"^FROM\s+(.+?)\s+TO\s+(.+)$", upper)
    if match:
        start = _parse_simple(match.group(1))
        end = _parse_simple(match.group(2))
        if _day_lower(start) > _day_upper(end):
            return GedcomDate(text, "unknown", None, None, "unparsed")
        return GedcomDate(text, "period", start, end, "FROM")
    # A few exports use FROM without TO; retain it as an open period.
    match = re.match(r"^FROM\s+(.+)$", upper)
    if match:
        return GedcomDate(text, "period", _parse_simple(match.group(1)), None, "FROM")
    match = re.match(r"^TO\s+(.+)$", upper)
    if match:
        return GedcomDate(text, "period", None, _parse_simple(match.group(1)), "TO")
    try:
        value = _parse_simple(upper)
    except ValueError:
        return GedcomDate(raw=text, precision="unknown", qualifier="unparsed")
    return GedcomDate(text, "exact", value, value)


_NUMERIC_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")


def _ambiguous_numeric(text: str) -> bool:
    """True when a numeric DD/MM/YYYY date has both day and month <= 12."""

    for match in _NUMERIC_DATE_RE.finditer(text):
        day, month = int(match.group(1)), int(match.group(2))
        if 1 <= day <= 12 and 1 <= month <= 12:
            return True
    return False


def parse_gedcom_date(raw: str | None) -> GedcomDate:
    """Parse a date, returning an explicit unknown value for invalid input."""

    try:
        parsed = _parse_gedcom_date(raw)
    except (TypeError, ValueError):
        return GedcomDate(
            raw="" if raw is None else str(raw),
            precision="unknown",
            qualifier="unparsed",
        )
    if parsed.precision != "unknown" and _ambiguous_numeric(parsed.raw):
        return GedcomDate(
            parsed.raw,
            parsed.precision,
            parsed.start,
            parsed.end,
            parsed.qualifier,
            ambiguous=True,
        )
    return parsed


def _day_lower(part: DatePart | None) -> date | None:
    if part is None:
        return None
    year, month, day = part
    return date(year, month or 1, day or 1)


def _day_upper(part: DatePart | None) -> date | None:
    if part is None:
        return None
    year, month, day = part
    if day is not None:
        return date(year, month or 1, day)
    if month is not None:
        return date(year, month, calendar.monthrange(year, month)[1])
    return date(year, 12, 31)


def date_bounds(value: GedcomDate | str | None) -> tuple[date | None, date | None]:
    """Return the earliest and latest calendar days consistent with a date."""

    parsed = parse_gedcom_date(value) if isinstance(value, str) or value is None else value
    if parsed.precision == "unknown":
        return None, None
    if parsed.precision == "before":
        return None, _day_upper(parsed.end)
    if parsed.precision == "after":
        return _day_lower(parsed.start), None
    return _day_lower(parsed.start), _day_upper(parsed.end or parsed.start)


def age_range_days(birth: GedcomDate | str, event: GedcomDate | str) -> tuple[int | None, int | None]:
    """Return minimum and maximum possible age in days without truncation."""

    birth_lower, birth_upper = date_bounds(birth)
    event_lower, event_upper = date_bounds(event)
    minimum = (event_lower - birth_upper).days if event_lower and birth_upper else None
    maximum = (event_upper - birth_lower).days if event_upper and birth_lower else None
    return minimum, maximum


def _normalise(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(char for char in decomposed if not unicodedata.combining(char)).lower()


_REPUBLICAN_MONTHS = {
    "vendemiaire": 1,
    "brumaire": 2,
    "frimaire": 3,
    "nivose": 4,
    "pluviose": 5,
    "ventose": 6,
    "germinal": 7,
    "floreal": 8,
    "prairial": 9,
    "messidor": 10,
    "thermidor": 11,
    "fructidor": 12,
}
_REPUBLICAN_NAMES = [
    "Vendémiaire",
    "Brumaire",
    "Frimaire",
    "Nivôse",
    "Pluviôse",
    "Ventôse",
    "Germinal",
    "Floréal",
    "Prairial",
    "Messidor",
    "Thermidor",
    "Fructidor",
]
_ROMAN_VALUES = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}


def _roman_to_int(value: str) -> int:
    text = value.upper().strip()
    if text.isdigit():
        return int(text)
    if not text or any(char not in _ROMAN_VALUES for char in text):
        raise ValueError(f"Invalid Roman numeral: {value}")
    total = 0
    previous = 0
    for char in reversed(text):
        number = _ROMAN_VALUES[char]
        if number < previous:
            total -= number
        else:
            total += number
            previous = number
    if total <= 0 or _int_to_roman(total) != text:
        raise ValueError(f"Invalid Roman numeral: {value}")
    return total


def _int_to_roman(value: int) -> str:
    if value <= 0:
        raise ValueError("Roman numerals are positive")
    result: list[str] = []
    for number, numeral in (
        (1000, "M"),
        (900, "CM"),
        (500, "D"),
        (400, "CD"),
        (100, "C"),
        (90, "XC"),
        (50, "L"),
        (40, "XL"),
        (10, "X"),
        (9, "IX"),
        (5, "V"),
        (4, "IV"),
        (1, "I"),
    ):
        count, value = divmod(value, number)
        result.append(numeral * count)
    return "".join(result)


def _parse_republican(text: str) -> tuple[int, int, int]:
    normalized = _normalise(text).replace("1ere", "1").replace("1er", "1").replace("1re", "1")
    normalized = re.sub(r"\s+", " ", normalized).strip(" .")
    complementary = bool(re.search(r"complementaire|sansculottide|sans-culottide|jour complementaire", normalized))
    if complementary:
        normalized = re.sub(
            r"^(?:le\s+)?(?:jours?\s+)?(?:complementaire|sansculottide|sans-culottide)s?\s*",
            "",
            normalized,
        )
        normalized = re.sub(r"\b(jours?|de)\b", " ", normalized)
    else:
        normalized = re.sub(r"^(?:le\s+)", "", normalized)
    normalized = normalized.replace("an ", " ").replace("annee ", " ")
    tokens = normalized.split()
    if complementary:
        # Remaining tokens are normally: day [de] year.
        numbers = [token for token in tokens if re.fullmatch(r"[0-9ivxlcdm]+", token, re.I)]
        if len(numbers) < 2:
            raise ValueError(f"Invalid complementary Republican date: {text}")
        day = _roman_to_int(numbers[0])
        year = _roman_to_int(numbers[-1])
        month = 13
    else:
        month_token = next((token for token in tokens if token in _REPUBLICAN_MONTHS), None)
        if month_token is None:
            raise ValueError(f"Unknown Republican month: {text}")
        month = _REPUBLICAN_MONTHS[month_token]
        month_index = tokens.index(month_token)
        before = tokens[:month_index]
        after = tokens[month_index + 1 :]
        day_token = next((token for token in before if re.fullmatch(r"[0-9ivxlcdm]+", token, re.I)), None)
        year_token = next((token for token in reversed(after) if re.fullmatch(r"[0-9ivxlcdm]+", token, re.I)), None)
        if day_token is None and before:
            day_token = before[-1]
        if year_token is None and after:
            year_token = after[-1]
        if day_token is None or year_token is None:
            raise ValueError(f"Invalid Republican date: {text}")
        day = _roman_to_int(day_token)
        year = _roman_to_int(year_token)
    if year < 1 or day < 1 or not 1 <= month <= 13:
        raise ValueError(f"Invalid Republican date: {text}")
    if month == 13 and day > 6:
        raise ValueError("Complementary days range from 1 to 6")
    if month <= 12 and day > 30:
        raise ValueError("Republican month days range from 1 to 30")
    return year, month, day


def _parse_gregorian(text: str) -> date:
    value = text.strip()
    try:
        return date.fromisoformat(value)
    except ValueError:
        pass
    for fmt in ("%d/%m/%Y", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    parsed = parse_gedcom_date(value)
    lower, _ = date_bounds(parsed)
    if parsed.precision == "exact" and lower is not None and parsed.start and parsed.start[1] and parsed.start[2]:
        return lower
    raise ValueError(f"Invalid Gregorian date: {text}")


def convert_republican_date(date_str: str, direction: str = "to_gregorian") -> str:
    """Convert between Republican and Gregorian dates using lazy convertdate.

    Republican input accepts Arabic or Roman day/year numerals, accented month
    names, and complementary days.  Gregorian input accepts ISO, ``DD/MM/YYYY``
    and exact GEDCOM ``D MMM YYYY`` forms.  The returned value is an ISO date
    for ``to_gregorian`` and a readable Republican date for ``to_republican``.
    """

    if direction not in {"to_gregorian", "to_republican"}:
        raise ValueError("direction must be 'to_gregorian' or 'to_republican'")
    try:
        from convertdate import french_republican
    except ImportError as exc:
        raise RuntimeError("Install stemma[mcp] to use Republican date conversion") from exc
    if direction == "to_gregorian":
        year, month, day = _parse_republican(date_str)
        gregorian = french_republican.to_gregorian(year, month, day)
        return date(*gregorian).isoformat()
    gregorian_date = _parse_gregorian(date_str)
    year, month, day = french_republican.from_gregorian(
        gregorian_date.year,
        gregorian_date.month,
        gregorian_date.day,
    )
    if month == 13:
        return f"Jour complémentaire {day} an {_int_to_roman(year)}"
    return f"{day} {_REPUBLICAN_NAMES[month - 1]} an {_int_to_roman(year)}"


# Accent-free Republican month tokens; a real month name is REQUIRED for
# detection, so a bare "an" (year) alone never matches.
_REPUBLICAN_MONTH_TOKENS = (
    "vendemiaire",
    "brumaire",
    "frimaire",
    "nivose",
    "pluviose",
    "ventose",
    "germinal",
    "floreal",
    "prairial",
    "messidor",
    "thermidor",
    "fructidor",
    "complementaire",
    "sans-culottide",
    "sans culottide",
    "sansculottide",
)
_GEDCOM_MONTH_ABBR = {number: abbr for abbr, number in _MONTHS.items()}


def _republican_month_match(normalized: str) -> re.Match[str] | None:
    for token in _REPUBLICAN_MONTH_TOKENS:
        match = re.search(rf"(?<![a-z]){re.escape(token)}s?(?![a-z])", normalized)
        if match is not None:
            return match
    return None


def detect_republican_date(text: str) -> dict[str, Any] | None:
    """Detect a French Republican date mention in free text.

    A real Republican month name (with or without accents) is required; a bare
    ``an`` never matches on its own.  Returns a warning dict carrying a
    converted ISO/GEDCOM suggestion when the mention is convertible, or a raw
    match warning when it is incomplete or the optional ``convertdate``
    dependency is missing.  Returns ``None`` when no Republican month appears.
    """

    if not isinstance(text, str) or not text.strip():
        return None
    normalized = _normalise(text)
    match = _republican_month_match(normalized)
    if match is None:
        return None
    raw = text.strip()
    result: dict[str, Any] = {
        "detected": True,
        "month": match.group(0),
        "raw": raw,
        "convertible": False,
        "iso": None,
        "gedcom": None,
    }
    candidates = [raw]
    window = text[max(0, match.start() - 40) : match.end() + 40].strip()
    if window and window != raw:
        candidates.append(window)
    iso: str | None = None
    error: Exception | None = None
    for candidate in candidates:
        try:
            iso = convert_republican_date(candidate, "to_gregorian")
            break
        except Exception as exc:  # ValueError, RuntimeError (missing convertdate)
            error = exc
    if iso is None:
        result["warning"] = {
            "code": "republican_date_incomplete",
            "message": (
                f"Republican date mention {raw!r} matched month {match.group(0)!r} "
                f"but is not convertible: {error}"
            ),
        }
        return result
    parsed = date.fromisoformat(iso)
    gedcom = f"{parsed.day} {_GEDCOM_MONTH_ABBR[parsed.month]} {parsed.year}".upper()
    result.update(
        {
            "convertible": True,
            "iso": iso,
            "gedcom": gedcom,
            "warning": {
                "code": "republican_date_detected",
                "message": (
                    f"Republican date {raw!r} converts to {iso} (GEDCOM suggestion: {gedcom}); "
                    "verify against the act image before recording"
                ),
            },
        }
    )
    return result


def check_act_date_order(event_date: Any, act_date: Any) -> dict[str, Any] | None:
    """Warn when a parseable act date clearly precedes the event it records.

    Both inputs accept GEDCOM date strings or :class:`GedcomDate` values.
    Following the bounds discipline used elsewhere, a warning is only emitted
    when the latest possible act day is still before the earliest possible
    event day; approximate or one-sided dates that cannot be ordered clearly
    return ``None``.
    """

    event = event_date if isinstance(event_date, GedcomDate) else parse_gedcom_date(event_date)
    act = act_date if isinstance(act_date, GedcomDate) else parse_gedcom_date(act_date)
    event_lower, _ = date_bounds(event)
    _, act_upper = date_bounds(act)
    if event_lower is None or act_upper is None:
        return None
    if act_upper >= event_lower:
        return None
    return {
        "code": "act_date_before_event",
        "event_date": event.raw,
        "act_date": act.raw,
        "event_lower": event_lower.isoformat(),
        "act_upper": act_upper.isoformat(),
        "warning": f"Act date {act.raw!r} clearly precedes event date {event.raw!r}",
    }


__all__ = [
    "GedcomDate",
    "age_range_days",
    "check_act_date_order",
    "convert_republican_date",
    "date_bounds",
    "detect_republican_date",
    "parse_gedcom_date",
]
