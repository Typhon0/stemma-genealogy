"""Archive-tuned, transparent identity resolution scoring.

The normalizers in this module are deliberately different: surnames receive
archive orthographic folding, while given names retain trailing vowels and
double consonants so gendered endings are not accidentally erased.  All
scoring is standard-library-only and returns its component points and conflicts.

Adapted from ideas in the ethical-genealogy-agent-kit project
(MIT License, commit d4785f2).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import date, datetime
from typing import Any

FUZZY_THRESHOLD = 0.85
MIN_FUZZY_LENGTH = 5

# Male and female classes are separate on purpose.  Parish Latin forms are
# included alongside the common English, Dutch, German, and French forms.
NAME_EQUIVALENTS = tuple(
    frozenset(group.split())
    for group in (
        "jean johannes joannes johan john jan hans",
        "guillaume guillelmus willem wilhelm wilhelmus william wm",
        "marie maria mary",
        "pierre petrus pieter peter",
        "jacques jacobus jacob jakob james",
        "antoine antonius anton anthony",
        "catherine catharina katharina kate",
        "marguerite margaretha margaret",
        "henri henricus heinrich hendrik henry",
        "francois franciscus frans franz francis",
        "elisabeth elizabeth elsbeth lisbeth",
        "anne anna ann antje",
        "nicolas nicolaas nikolaus klaas nicholas",
        "louis lewis ludwig lodewijk",
        "charles carl karl karel carolus",
        "joseph josef jos giuseppe",
        "philippe philippus philip phillip",
        "michel michiel michael",
        "thomas thomas tomas",
        "martin martinus",
        "martine martina",
        "francoise francisca",
        "michele michaela",
        "daniel danielis",
        "daniele daniela",
        "bernard bernardus",
        "bernarde bernarda",
        "justin justinus",
        "justine justina",
        "augustin augustinus",
        "augustine augustina",
    )
)

# Group indexes are kept explicit so a fuzzy match cannot bridge a male and a
# female class merely because their spellings are close.
_MALE_GROUP_INDEXES = {0, 1, 3, 4, 5, 8, 9, 12, 13, 14, 15, 16, 17, 18, 19, 23, 25, 27, 29}
_FEMALE_GROUP_INDEXES = {2, 6, 7, 10, 11, 20, 21, 22, 24, 26, 28, 30}
_GENDER_BY_NAME: dict[str, str] = {}
for _index, _group in enumerate(NAME_EQUIVALENTS):
    _gender = "m" if _index in _MALE_GROUP_INDEXES else "f" if _index in _FEMALE_GROUP_INDEXES else ""
    for _name in _group:
        if _gender:
            _GENDER_BY_NAME[_name] = _gender

_SURNAME_PARTICLES = {"de", "du", "des", "la", "le", "van", "der", "den", "von"}
_CONSONANTS = "bcdfghjklmnpqrstvwxz"
_GENDERED_ENDINGS = (("in", "ine"), ("is", "ise"), ("us", "a"), ("o", "a"), ("in", "ina"), ("is", "isa"))


def _strip_diacritics(text: str) -> str:
    """Fold accents and the common non-decomposing Latin letters."""

    translated = str(text).translate(
        str.maketrans(
            {
                "ø": "o",
                "Ø": "O",
                "ł": "l",
                "Ł": "L",
                "đ": "d",
                "Đ": "D",
                "æ": "ae",
                "Æ": "AE",
                "œ": "oe",
                "Œ": "OE",
                "ß": "ss",
                "ẞ": "SS",
            }
        )
    )
    decomposed = unicodedata.normalize("NFKD", translated)
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def _split_forms(value: Any) -> list[str]:
    """Split scalar, sequence, and ``A|B`` name values into alternatives."""

    if value is None:
        return []
    if isinstance(value, Mapping):
        value = value.get("name", value.get("value", value.get("id", "")))
    raw_values = (
        list(value)
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))
        else [value]
    )
    forms: list[str] = []
    for raw in raw_values:
        if raw is None:
            continue
        for form in str(raw).split("|"):
            if form.strip():
                forms.append(form.strip())
    return forms


def _normalize_given_form(text: str) -> str:
    value = _strip_diacritics(text).casefold()
    value = re.sub(r"[^\w\s]", " ", value, flags=re.UNICODE)
    return " ".join(value.replace("_", " ").split())


def normalize_given(text: str) -> str:
    """Normalize given names without removing vowels or double consonants."""

    return "|".join(_normalize_given_form(form) for form in _split_forms(text))


def _fold_patronymic(value: str) -> str:
    for suffix in ("sen", "son", "sz", "dr"):
        if value.endswith(suffix) and len(value) - len(suffix) >= 3:
            return value[: -len(suffix)]
    # Keep at least three stem characters when folding a final patronymic -s.
    if value.endswith("s") and len(value) >= 4:
        return value[:-1]
    return value


def _normalize_surname_form(text: str) -> str:
    value = _strip_diacritics(text).casefold()
    value = re.sub(r"[^a-z0-9]+", " ", value)
    tokens = value.split()
    while tokens and tokens[0] in _SURNAME_PARTICLES:
        tokens.pop(0)
    value = "".join(tokens)
    if not value:
        return ""
    if value.startswith("mc"):
        value = "mac" + value[2:]
    value = value.replace("ck", "k").replace("ph", "f").replace("th", "t")
    # The b in Lefebvre is a silent archive spelling variant.
    value = re.sub(r"f(e)b(?=v)", r"f\1", value)
    value = re.sub(r"([" + _CONSONANTS + r"])\1+", r"\1", value)
    value = _fold_patronymic(value)
    if len(value) >= 4 and value.endswith("e"):
        value = value[:-1]
    return value


def normalize_surname(text: str) -> str:
    """Normalize surname particles, patronymics, and archive spelling variants."""

    return "|".join(_normalize_surname_form(form) for form in _split_forms(text))


def damerau_levenshtein(a: str, b: str) -> int:
    """Return the symmetric Damerau-Levenshtein edit distance."""

    left = str(a)
    right = str(b)
    if left == right:
        return 0
    left_length = len(left)
    right_length = len(right)
    if not left_length:
        return right_length
    if not right_length:
        return left_length

    # Lowrance-Wagner dynamic programming also handles multiple edits involving
    # a transposed substring, unlike the simpler optimal-string-alignment DP.
    maximum = left_length + right_length
    distances = [[0] * (right_length + 2) for _ in range(left_length + 2)]
    distances[0][0] = maximum
    for i in range(left_length + 1):
        distances[i + 1][0] = maximum
        distances[i + 1][1] = i
    for j in range(right_length + 1):
        distances[0][j + 1] = maximum
        distances[1][j + 1] = j
    last_row: dict[str, int] = {}
    for i in range(1, left_length + 1):
        last_match_column = 0
        for j in range(1, right_length + 1):
            matching_row = last_row.get(right[j - 1], 0)
            matching_column = last_match_column
            cost = 1
            if left[i - 1] == right[j - 1]:
                cost = 0
                last_match_column = j
            distances[i + 1][j + 1] = min(
                distances[i][j] + cost,
                distances[i + 1][j] + 1,
                distances[i][j + 1] + 1,
                distances[matching_row][matching_column]
                + (i - matching_row - 1)
                + 1
                + (j - matching_column - 1),
            )
        last_row[left[i - 1]] = i
    return distances[left_length + 1][right_length + 1]


def normalized_similarity(a: str, b: str) -> float:
    """Return ``1 - distance / max(len(a), len(b))`` with empty-string handling."""

    left = str(a)
    right = str(b)
    denominator = max(len(left), len(right))
    if denominator == 0:
        return 1.0
    return max(0.0, 1.0 - damerau_levenshtein(left, right) / denominator)


def _equivalent_given(a: str, b: str) -> bool:
    return a == b or any(a in group and b in group for group in NAME_EQUIVALENTS)


def _gendered_ending_pair(a: str, b: str) -> bool:
    if a == b:
        return False
    if a + "e" == b or b + "e" == a:
        return True
    for left_ending, right_ending in _GENDERED_ENDINGS:
        if (
            a.endswith(left_ending)
            and b.endswith(right_ending)
            and a[: -len(left_ending)] == b[: -len(right_ending)]
        ):
            return True
        if (
            b.endswith(left_ending)
            and a.endswith(right_ending)
            and b[: -len(left_ending)] == a[: -len(right_ending)]
        ):
            return True
    return False


def _compare_given_form(a: str, b: str) -> float:
    # Exact and declared equivalents intentionally precede every fuzzy/gender
    # guard: marie/maria and jean/johannes are full matches.
    if _equivalent_given(a, b):
        return 1.0
    if len(a) < MIN_FUZZY_LENGTH or len(b) < MIN_FUZZY_LENGTH:
        return 0.0
    similarity = normalized_similarity(a, b)
    if similarity < FUZZY_THRESHOLD or _gendered_ending_pair(a, b):
        return 0.0
    gender_a = _GENDER_BY_NAME.get(a)
    gender_b = _GENDER_BY_NAME.get(b)
    if gender_a and gender_b and gender_a != gender_b:
        return 0.0
    return similarity


def compare_given(a: Any, b: Any) -> float:
    """Return the best accepted given-name match score, or ``0.0``.

    ``A|B`` alternatives and sequences are compared pairwise.  A refused
    gendered fuzzy match returns zero rather than a deceptively high raw
    similarity score.
    """

    left_forms = [normalize_given(form) for form in _split_forms(a)]
    right_forms = [normalize_given(form) for form in _split_forms(b)]
    return max(
        (
            _compare_given_form(left, right)
            for left in left_forms
            if left
            for right in right_forms
            if right
        ),
        default=0.0,
    )


def _compare_surname_form(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if len(a) < MIN_FUZZY_LENGTH or len(b) < MIN_FUZZY_LENGTH:
        return 0.0
    similarity = normalized_similarity(a, b)
    return similarity if similarity >= FUZZY_THRESHOLD else 0.0


def compare_surname(a: Any, b: Any) -> float:
    """Return the best accepted archive-normalized surname match score."""

    left_forms = [normalize_surname(form) for form in _split_forms(a)]
    right_forms = [normalize_surname(form) for form in _split_forms(b)]
    return max(
        (
            _compare_surname_form(left, right)
            for left in left_forms
            if left
            for right in right_forms
            if right
        ),
        default=0.0,
    )


def _value(record: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in record and record[key] is not None and record[key] != "":
            return record[key]
    for nested_key in ("identity", "person", "record"):
        nested = record.get(nested_key)
        if isinstance(nested, Mapping):
            for key in keys:
                if key in nested and nested[key] is not None and nested[key] != "":
                    return nested[key]
    return None


def _first_scalar(value: Any) -> Any:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return value[0] if value else None
    return value


def _name_parts(record: Mapping[str, Any]) -> tuple[Any, Any]:
    given = _value(record, "given", "given_name", "first_name", "forename", "prenom")
    surname = _value(record, "surname", "family_name", "last_name", "nom", "family")
    full = _first_scalar(_value(record, "name", "full_name", "names"))
    if full is not None and isinstance(full, Mapping):
        full = _value(full, "name", "full_name", "value")
    if full is not None and (given is None or surname is None):
        text = str(full).strip()
        if "/" in text:
            pieces = text.split("/")
            parsed_given = pieces[0].strip()
            parsed_surname = pieces[1].strip() if len(pieces) > 1 else ""
        else:
            tokens = text.split()
            parsed_given = " ".join(tokens[:-1]) if len(tokens) > 1 else text
            parsed_surname = tokens[-1] if len(tokens) > 1 else ""
        if given is None:
            given = parsed_given
        if surname is None:
            surname = parsed_surname
    return given, surname


def _year(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (datetime, date)):
        return value.year
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, Mapping):
        for key in ("year", "start", "lower", "raw", "date", "value", "born"):
            if key in value:
                parsed = _year(value[key])
                if parsed is not None:
                    return parsed
        return None
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        for item in value:
            parsed = _year(item)
            if parsed is not None:
                return parsed
        return None
    text = str(value).strip()
    if not text or text in {"?", "unknown", "None"}:
        return None
    if re.fullmatch(r"\d{1,4}", text):
        return int(text)
    match = re.search(r"(?<!\d)(\d{4})(?!\d)", text)
    return int(match.group(1)) if match else None


def _born_value(record: Mapping[str, Any]) -> Any:
    return _value(
        record,
        "born",
        "birth_year",
        "born_year",
        "birth",
        "birth_date",
        "date_of_birth",
        "birthyear",
    )


def _death_value(record: Mapping[str, Any]) -> Any:
    return _value(record, "died", "died_year", "death_year", "death", "death_date", "date_of_death", "deat")


def _child_born_value(record: Mapping[str, Any]) -> Any:
    return _value(
        record,
        "child_born",
        "child_born_year",
        "child_birth_year",
        "child_birth",
        "birth_of_child",
    )


def _boolean(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().casefold() in {"1", "true", "yes", "y", "by_self", "declarative"}
    return bool(value)


def _by_self(record: Mapping[str, Any]) -> bool:
    value = _value(record, "by_self", "born_by_self", "birth_by_self", "declarative_birth")
    if value is not None:
        return _boolean(value)
    born = _value(record, "born", "birth")
    return isinstance(born, Mapping) and _boolean(born.get("by_self", False))


def _proven_death_year(record: Mapping[str, Any]) -> int | None:
    proof = _value(record, "death_proven", "died_proven", "death_is_proven")
    death = _death_value(record)
    if proof is None and isinstance(death, Mapping):
        proof = death.get("proven", death.get("is_proven"))
    if proof is not None and not _boolean(proof):
        return None
    return _year(death)


def _sex(value: Any) -> str:
    if isinstance(value, Mapping):
        value = _value(value, "sex", "gender", "code", "value")
    if value is None:
        return ""
    text = str(value).strip().casefold()
    if text in {"m", "male", "man", "h", "homme", "masculin"}:
        return "m"
    if text in {"f", "female", "woman", "femme", "feminin", "feminine"}:
        return "f"
    return ""


def _normalize_place(value: Any) -> list[str]:
    forms: list[str] = []
    for form in _split_forms(value):
        normalized = _strip_diacritics(form).casefold()
        normalized = re.sub(r"[^\w\s]", " ", normalized, flags=re.UNICODE)
        normalized = " ".join(normalized.replace("_", " ").split())
        if normalized:
            forms.append(normalized)
    return forms


def _places_match(a: Any, b: Any) -> bool | None:
    left = _normalize_place(a)
    right = _normalize_place(b)
    if not left or not right:
        return None
    return any(left_item == right_item for left_item in left for right_item in right)


def _person_match(a: Any, b: Any) -> bool | None:
    if a is None or b is None or a == "" or b == "":
        return None
    if (
        isinstance(a, Sequence)
        and not isinstance(a, (str, bytes, bytearray))
        or isinstance(b, Sequence)
        and not isinstance(b, (str, bytes, bytearray))
    ):
        left_values = list(a) if isinstance(a, Sequence) and not isinstance(a, (str, bytes, bytearray)) else [a]
        right_values = list(b) if isinstance(b, Sequence) and not isinstance(b, (str, bytes, bytearray)) else [b]
        comparisons = [_person_match(left, right) for left in left_values for right in right_values]
        known = [comparison for comparison in comparisons if comparison is not None]
        return any(known) if known else None
    if isinstance(a, Mapping) or isinstance(b, Mapping):
        left = a if isinstance(a, Mapping) else {"name": a}
        right = b if isinstance(b, Mapping) else {"name": b}
        left_id = _value(left, "id", "xref", "identifier")
        right_id = _value(right, "id", "xref", "identifier")
        if left_id is not None and right_id is not None:
            return str(left_id).strip("@") == str(right_id).strip("@")
        left_given, left_surname = _name_parts(left)
        right_given, right_surname = _name_parts(right)
        comparisons: list[bool] = []
        if left_given is not None and right_given is not None:
            comparisons.append(compare_given(left_given, right_given) > 0)
        if left_surname is not None and right_surname is not None:
            comparisons.append(compare_surname(left_surname, right_surname) > 0)
        return all(comparisons) if comparisons else None
    left_forms = _normalize_place(a)
    right_forms = _normalize_place(b)
    if not left_forms or not right_forms:
        return None
    for left in left_forms:
        for right in right_forms:
            if left == right:
                return True
            if min(len(left), len(right)) >= MIN_FUZZY_LENGTH and normalized_similarity(left, right) >= FUZZY_THRESHOLD:
                return True
    return False


def _related_value(record: Mapping[str, Any], role: str) -> Any:
    value = _value(record, role, role + "_name", role + "_person")
    if value is not None:
        return value
    family = record.get("family")
    if isinstance(family, Mapping):
        return _value(family, role, role + "_name")
    parents = record.get("parents")
    if role in {"father", "mother"} and isinstance(parents, Mapping):
        return _value(parents, role, role + "_name")
    return None


def _event_years(record: Mapping[str, Any]) -> list[int]:
    values: list[Any] = []
    direct_keys = (
        "event_year",
        "event_years",
        "active_event_year",
        "active_event_years",
        "active_year",
        "active_years",
        "record_year",
        "floruit",
        "activity_year",
    )
    for key in direct_keys:
        value = _value(record, key)
        if value is None:
            continue
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            values.extend(value)
        else:
            values.append(value)
    for key in ("events", "active_events", "life_events", "activities"):
        value = record.get(key)
        if value is None:
            continue
        if isinstance(value, Mapping):
            for event_name, event_value in value.items():
                if str(event_name).casefold() in {"death", "deat", "died", "burial", "buri"}:
                    continue
                values.append(event_value)
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            values.extend(value)
        else:
            values.append(value)
    years: list[int] = []
    for value in values:
        if isinstance(value, Mapping):
            value = _value(value, "year", "event_year", "date", "when", "value")
        parsed = _year(value)
        if parsed is not None:
            years.append(parsed)
    return years


def _hard_impossibilities(record_a: Mapping[str, Any], record_b: Mapping[str, Any]) -> list[dict[str, Any]]:
    hard: list[dict[str, Any]] = []
    sex_a = _sex(_value(record_a, "sex", "gender"))
    sex_b = _sex(_value(record_b, "sex", "gender"))
    if sex_a and sex_b and sex_a != sex_b:
        hard.append({"code": "opposite_sex", "record": "both", "a": sex_a, "b": sex_b})

    for side, record in (("a", record_a), ("b", record_b)):
        child_born = _year(_child_born_value(record))
        if child_born is not None:
            own_born = _year(_born_value(record))
            if own_born is not None and child_born - own_born < 12:
                hard.append(
                    {
                        "code": "parent_younger_than_12",
                        "record": side,
                        "parent_born": own_born,
                        "child_born": child_born,
                    }
                )
            for role in ("father", "mother", "parent"):
                parent = _related_value(record, role)
                parent_born = _year(_value(record, role + "_born", role + "_birth_year", role + "_birth"))
                if isinstance(parent, Mapping):
                    parent_born = _year(_born_value(parent)) or parent_born
                if parent_born is not None and child_born - parent_born < 12:
                    hard.append(
                        {
                            "code": "parent_younger_than_12",
                            "record": side,
                            "role": role,
                            "parent_born": parent_born,
                            "child_born": child_born,
                        }
                    )
        death = _proven_death_year(record)
        if death is not None:
            for event_year in _event_years(record):
                if event_year > death:
                    hard.append(
                        {
                            "code": "active_event_after_death",
                            "record": side,
                            "death_year": death,
                            "event_year": event_year,
                        }
                    )
    return hard


def _component(
    components: dict[str, dict[str, Any]],
    tally: dict[str, Any],
    field: str,
    points: int,
    status: str,
    a: Any,
    b: Any,
    *,
    family: bool = False,
) -> None:
    components[field] = {"points": points, "status": status, "a": deepcopy(a), "b": deepcopy(b)}
    tally["score"] += points
    if points > 0:
        tally["agreements"] += 1
        tally["agreement_fields"].append(field)
        if family:
            tally["family_agreement"] = True
    elif points < 0:
        tally["conflicts"] += 1
        tally["conflict_fields"].append(field)


def score_identity(record_a: Mapping[str, Any], record_b: Mapping[str, Any]) -> dict[str, Any]:
    """Score two records and return a transparent three-band verdict.

    Missing values are neutral.  Hard biological/sex/death contradictions are
    immediately ``likely_different``; a declarative ``by_self`` age gap instead
    blocks ``likely_same`` and leaves the pair in ``needs_human``.
    """

    if not isinstance(record_a, Mapping) or not isinstance(record_b, Mapping):
        raise TypeError("score_identity expects two mapping records")
    components: dict[str, dict[str, Any]] = {}
    tally: dict[str, Any] = {
        "score": 0,
        "agreements": 0,
        "conflicts": 0,
        "agreement_fields": [],
        "conflict_fields": [],
        "family_agreement": False,
        "blocks_likely_same": False,
    }
    given_a, surname_a = _name_parts(record_a)
    given_b, surname_b = _name_parts(record_b)

    if given_a is not None and given_b is not None:
        match = compare_given(given_a, given_b)
        _component(
            components,
            tally,
            "given",
            3 if match > 0 else -5,
            "agree" if match > 0 else "conflict",
            given_a,
            given_b,
        )
    if surname_a is not None and surname_b is not None:
        match = compare_surname(surname_a, surname_b)
        _component(
            components,
            tally,
            "surname",
            4 if match > 0 else -4,
            "agree" if match > 0 else "conflict",
            surname_a,
            surname_b,
        )

    born_a = _born_value(record_a)
    born_b = _born_value(record_b)
    if born_a is not None and born_b is not None:
        year_a = _year(born_a)
        year_b = _year(born_b)
        if year_a is not None and year_b is not None:
            gap = abs(year_a - year_b)
            by_self_pair = _by_self(record_a) and _by_self(record_b)
            declarative_gap = by_self_pair and gap > 3
            if declarative_gap:
                tally["blocks_likely_same"] = True
            points = 3 if gap == 0 else -5 if declarative_gap else -4
            status = "agree" if gap == 0 else "declarative_age_gap" if declarative_gap else "conflict"
            _component(components, tally, "born", points, status, born_a, born_b)
            components["born"]["year_a"] = year_a
            components["born"]["year_b"] = year_b
            components["born"]["age_gap"] = gap
            components["born"]["by_self"] = by_self_pair
            components["born"]["declarative_age_gap"] = declarative_gap
        else:
            match = _places_match(born_a, born_b)
            points = 3 if match else -4
            _component(components, tally, "born", points, "agree" if match else "conflict", born_a, born_b)

    for field, keys, positive, negative in (
        ("birth_place", ("birth_place", "birthplace", "place_of_birth", "birth_place_name"), 2, -2),
        ("residence", ("residence", "residence_place", "residences", "address"), 2, 0),
    ):
        value_a = _value(record_a, *keys)
        value_b = _value(record_b, *keys)
        if field == "birth_place":
            birth_a = _value(record_a, "birth")
            birth_b = _value(record_b, "birth")
            if value_a is None and isinstance(birth_a, Mapping):
                value_a = _value(birth_a, "place", "birth_place")
            if value_b is None and isinstance(birth_b, Mapping):
                value_b = _value(birth_b, "place", "birth_place")
        match = _places_match(value_a, value_b)
        if match is not None:
            points = positive if match else negative
            status = "agree" if match else "neutral" if points == 0 else "conflict"
            _component(components, tally, field, points, status, value_a, value_b)

    for role, positive, negative in (("father", 3, -3), ("mother", 3, -3), ("spouse", 3, -1)):
        value_a = _related_value(record_a, role)
        value_b = _related_value(record_b, role)
        match = _person_match(value_a, value_b)
        if match is not None:
            points = positive if match else negative
            _component(components, tally, role, points, "agree" if match else "conflict", value_a, value_b, family=True)

    sex_value_a = _value(record_a, "sex", "gender")
    sex_value_b = _value(record_b, "sex", "gender")
    sex_a = _sex(sex_value_a)
    sex_b = _sex(sex_value_b)
    if sex_a and sex_b:
        if sex_a == sex_b:
            _component(components, tally, "sex", 1, "agree", sex_value_a, sex_value_b)
        else:
            _component(components, tally, "sex", 0, "hard_conflict", sex_value_a, sex_value_b)

    hard_details = _hard_impossibilities(record_a, record_b)
    hard_codes = [item["code"] for item in hard_details]
    tally["conflicts"] += len(hard_codes)
    tally["conflict_fields"].extend(hard_codes)
    score = int(tally["score"])
    blocks = bool(tally["blocks_likely_same"])
    if hard_codes:
        verdict = "likely_different"
    elif blocks:
        verdict = "needs_human"
    elif score >= 12 and tally["family_agreement"] and not blocks:
        verdict = "likely_same"
    elif score < 0 and tally["conflicts"] >= tally["agreements"]:
        verdict = "likely_different"
    else:
        verdict = "needs_human"
    return {
        "score": score,
        "verdict": verdict,
        "components": components,
        "agreements": tally["agreements"],
        "conflicts": tally["conflicts"],
        "agreement_fields": tally["agreement_fields"],
        "conflict_fields": tally["conflict_fields"],
        "family_agreement": tally["family_agreement"],
        "hard_conflicts": hard_codes,
        "hard_impossibilities": deepcopy(hard_codes),
        "hard_conflict_details": hard_details,
        "hard_conflict": bool(hard_codes),
        "blocks_likely_same": blocks,
        "ambiguous_candidates": False,
    }


def rank_candidates(
    target: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]] | Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Rank candidates by descending score and flag ambiguous likely matches."""

    if isinstance(candidates, Mapping):
        candidate_items = []
        for identifier, candidate in candidates.items():
            if isinstance(candidate, Mapping):
                value = dict(candidate)
                value.setdefault("id", identifier)
                candidate_items.append(value)
    else:
        candidate_items = list(candidates)
    ranked: list[dict[str, Any]] = []
    for index, candidate in enumerate(candidate_items):
        if not isinstance(candidate, Mapping):
            raise TypeError("every candidate must be a mapping")
        result = score_identity(target, candidate)
        result["candidate"] = deepcopy(dict(candidate))
        result["candidate_index"] = index
        if "id" in candidate:
            result["id"] = candidate["id"]
            result["candidate_id"] = candidate["id"]
        ranked.append(result)
    ranked.sort(key=lambda item: -item["score"])
    qualifying = [item for item in ranked if item["verdict"] == "likely_same"]
    ambiguous = len(qualifying) >= 2
    if ambiguous:
        for item in qualifying:
            item["verdict"] = "needs_human"
            item["ambiguous_candidates"] = True
            item["downgraded_from"] = "likely_same"
    return {
        "target": deepcopy(dict(target)),
        "candidates": ranked,
        "results": ranked,
        "ranked": ranked,
        "ambiguous_candidates": ambiguous,
        "likely_same_count": len(qualifying) if not ambiguous else 0,
        "qualifying_candidate_count": len(qualifying),
    }


__all__ = [
    "FUZZY_THRESHOLD",
    "MIN_FUZZY_LENGTH",
    "NAME_EQUIVALENTS",
    "compare_given",
    "compare_surname",
    "damerau_levenshtein",
    "normalize_given",
    "normalize_surname",
    "normalized_similarity",
    "rank_candidates",
    "score_identity",
]
