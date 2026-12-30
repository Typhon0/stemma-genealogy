"""Unified GEDCOM 5.5.1 parsing, validation, query, audit, and diff engine."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import yaml

from .dates import GedcomDate, age_range_days, date_bounds, parse_gedcom_date
from .gedcom_redact import redact_gedcom

_POINTER_TAGS = {
    "SOUR": "SOUR",
    "HUSB": "INDI",
    "WIFE": "INDI",
    "CHIL": "INDI",
    "FAMC": "FAM",
    "FAMS": "FAM",
    "SUBM": "SUBM",
    "NOTE": "NOTE",
    "REPO": "REPO",
    "OBJE": "OBJE",
    "ASSO": "INDI",
}
_EVENT_TAGS = {
    "BIRT",
    "CHR",
    "DEAT",
    "BURI",
    "CREM",
    "ADOP",
    "BAPM",
    "BARM",
    "BASM",
    "BLES",
    "CENS",
    "DIV",
    "DIVF",
    "EMIG",
    "GRAD",
    "IMMI",
    "MARR",
    "MARC",
    "MARL",
    "MARS",
    "NATU",
    "ORDN",
    "PROB",
    "RETI",
    "RESI",
    "WILL",
    "EVEN",
    "FACT",
}
_LINE_RE = re.compile(r"^(?P<level>\d+)\s+(?:(?P<xref>@[^@\s]+@)\s+)?(?P<tag>[A-Za-z0-9_]+)(?:\s+(?P<value>.*))?$")
_POINTER_RE = re.compile(r"^@[^@\s]+@$")
_SOURCE_TOKEN_RE = re.compile(r"\bSRC-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*\b", re.IGNORECASE)
_SECRET_NAMES = r"token|access_token|api_?key|apikey|secret|password|passwd|session|key|sig|signature"
_URL_SECRET_PATTERNS = {
    "token": re.compile(r"\btoken\s*=", re.IGNORECASE),
    "access_token": re.compile(r"\baccess_token\s*=", re.IGNORECASE),
    "api_key": re.compile(r"\bapi_?key\s*=", re.IGNORECASE),
    "key": re.compile(r"\bkey\s*=", re.IGNORECASE),
    "secret": re.compile(r"\bsecret\s*=", re.IGNORECASE),
    "password": re.compile(r"\bpass(?:word|wd)?\s*=", re.IGNORECASE),
    "signature": re.compile(r"\b(?:sig|signature)\s*=", re.IGNORECASE),
    "session": re.compile(r"\bsession\s*=", re.IGNORECASE),
    "jsessionid": re.compile(r"jsessionid", re.IGNORECASE),
    "bearer": re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE),
    "user:pass@": re.compile(r"://[^\s/@]+:[^\s/@]+@"),
    # URL-encoded assignments (token%3D...) and quoted parameter names
    # ("token": / 'api_key':).  Word boundaries keep ordinary words such as
    # "author", "monkey", or "design" from matching.
    "encoded_assignment": re.compile(rf"(?:{_SECRET_NAMES})%3[dD]", re.IGNORECASE),
    "quoted_assignment": re.compile(rf"[\"'](?:{_SECRET_NAMES})[\"']\s*:", re.IGNORECASE),
}


@dataclass
class GedcomIssue:
    """One actionable validation or audit finding."""

    code: str
    message: str
    severity: str = "error"
    line: int | None = None
    xref: str | None = None
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "severity": self.severity,
        }
        if self.line is not None:
            result["line"] = self.line
        if self.xref is not None:
            result["xref"] = self.xref
        if self.data:
            result["data"] = self.data
        return result

    def __str__(self) -> str:
        location = f" line {self.line}" if self.line is not None else ""
        return f"{self.severity}:{self.code}{location}: {self.message}"


class GedcomReport(dict):
    """Dictionary report with convenient attributes for Python callers."""

    def __init__(self, issues: Iterable[GedcomIssue] = (), **extra: Any):
        self.issues = list(issues)
        errors = [issue.to_dict() for issue in self.issues if issue.severity == "error"]
        warnings = [issue.to_dict() for issue in self.issues if issue.severity == "warning"]
        super().__init__(
            valid=not errors,
            errors=errors,
            warnings=warnings,
            issues=[issue.to_dict() for issue in self.issues],
            error_count=len(errors),
            warning_count=len(warnings),
            **extra,
        )

    @property
    def valid(self) -> bool:
        return bool(self["valid"])

    @property
    def errors(self) -> list[dict[str, Any]]:
        return self["errors"]

    @property
    def warnings(self) -> list[dict[str, Any]]:
        return self["warnings"]


@dataclass
class GedcomLine:
    """A parsed GEDCOM line and its children."""

    level: int
    tag: str
    value: str = ""
    xref: str | None = None
    raw: str = ""
    number: int = 0
    children: list[GedcomLine] = field(default_factory=list)
    parent: GedcomLine | None = field(default=None, repr=False, compare=False)

    def child(self, tag: str) -> GedcomLine | None:
        return next((child for child in self.children if child.tag == tag), None)

    def children_named(self, tag: str) -> list[GedcomLine]:
        return [child for child in self.children if child.tag == tag]

    def walk(self) -> Iterable[GedcomLine]:
        yield self
        for child in self.children:
            yield from child.walk()


@dataclass
class GedcomDocument:
    """Parsed GEDCOM text plus structural findings."""

    text: str
    roots: list[GedcomLine]
    records: dict[str, GedcomLine]
    issues: list[GedcomIssue]
    source_index: Any = None

    def add_issue(
        self,
        code: str,
        message: str,
        *,
        severity: str = "error",
        line: GedcomLine | int | None = None,
        xref: str | None = None,
        **data: Any,
    ) -> None:
        line_number = line.number if isinstance(line, GedcomLine) else line
        if xref is None and isinstance(line, GedcomLine):
            xref = line.xref
        self.issues.append(GedcomIssue(code, message, severity, line_number, xref, data))

    def check(self) -> GedcomReport:
        return GedcomReport(self.issues, record_count=len(self.records))

    def audit(self, thresholds: Mapping[str, Any] | None = None, **kwargs: Any) -> GedcomReport:
        options = dict(thresholds or {})
        options.update(kwargs)
        findings = biological_audit(self, **options)
        return GedcomReport(
            [*self.issues, *findings],
            record_count=len(self.records),
            event_evidence=event_evidence(self),
        )

    def query(
        self,
        text: str,
        mode: str = "fuzzy",
        max_results: int = 15,
        offset: int = 0,
        fields: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        return query_document(self, text, mode, max_results, offset, fields)

    def individual(self, xref: str) -> GedcomLine | None:
        return self.records.get(xref if xref.startswith("@") else f"@{xref}@")


class GedcomModel:
    """Object-oriented facade around :class:`GedcomDocument`."""

    def __init__(self, source: str | bytes | Path, **options: Any):
        self.document = parse_gedcom(source, **options)

    @classmethod
    def from_path(cls, path: str | Path, **options: Any) -> GedcomModel:
        return cls(Path(path), **options)

    @classmethod
    def parse(cls, source: str | bytes | Path, **options: Any) -> GedcomModel:
        return cls(source, **options)

    @property
    def records(self) -> dict[str, GedcomLine]:
        return self.document.records

    @property
    def issues(self) -> list[GedcomIssue]:
        return self.document.issues

    def check(self) -> GedcomReport:
        return self.document.check()

    def audit(self, thresholds: Mapping[str, Any] | None = None, **kwargs: Any) -> GedcomReport:
        return self.document.audit(thresholds, **kwargs)

    def query(
        self,
        text: str,
        mode: str = "fuzzy",
        max_results: int = 15,
        offset: int = 0,
        fields: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        return self.document.query(text, mode, max_results, offset, fields)

    def semantic_diff(self, other: str | bytes | Path | GedcomDocument | GedcomModel) -> dict[str, Any]:
        if isinstance(other, GedcomModel):
            other_text = other.document.text
        elif isinstance(other, GedcomDocument):
            other_text = other.text
        else:
            other_text = other
        return semantic_diff(self.document.text, other_text)


def _coerce_bytes(source: str | bytes | Path, *, forbid_bom: bool = True) -> tuple[str, list[GedcomIssue]]:
    issues: list[GedcomIssue] = []
    if isinstance(source, Path):
        data = source.read_bytes()
    elif isinstance(source, bytes):
        data = source
    else:
        return source, issues
    if data.startswith(b"\xef\xbb\xbf"):
        if forbid_bom:
            issues.append(GedcomIssue("bom", "UTF-8 BOM is forbidden", line=1))
        data = data[3:]
    # Inspect raw bytes line-by-line BEFORE strict UTF-8 decoding so a
    # multi-byte sequence split across a CONC boundary is reported with its
    # own code instead of surfacing only as a generic decode failure.
    issues.extend(_conc_split_utf8_issues(data))
    try:
        return data.decode("utf-8"), issues
    except UnicodeDecodeError as exc:
        issues.append(GedcomIssue("encoding", f"Strict UTF-8 decoding failed: {exc}", line=1))
        return data.decode("utf-8", errors="replace"), issues


_CONC_LINE_RE = re.compile(rb"^[0-9]+[ \t]+CONC(?:[ \t](?P<value>.*))?$")


def _conc_split_utf8_issues(data: bytes) -> list[GedcomIssue]:
    """Detect multi-byte UTF-8 sequences split across a CONC line boundary.

    A line that ends mid-sequence (``unexpected end of data``) followed by a
    CONC line whose value starts with a continuation byte (``0x80``-``0xBF``)
    proves the split; the newline between them breaks strict UTF-8 decoding.
    """

    issues: list[GedcomIssue] = []
    lines = data.split(b"\n")
    for index in range(len(lines) - 1):
        try:
            lines[index].decode("utf-8")
            continue
        except UnicodeDecodeError as exc:
            if exc.reason != "unexpected end of data":
                continue
        match = _CONC_LINE_RE.match(lines[index + 1])
        if match is None:
            continue
        value = match.group("value") or b""
        if value and 0x80 <= value[0] <= 0xBF:
            issues.append(
                GedcomIssue(
                    "conc_splits_utf8",
                    f"Line {index + 2} (CONC) continues a multi-byte UTF-8 sequence split from line {index + 1}; "
                    "keep each note value on a single UTF-8 line",
                    line=index + 1,
                )
            )
    return issues


def _index_ids(source_index: Any) -> set[str] | None:
    if source_index is None:
        return None
    if isinstance(source_index, (str, Path)):
        path = Path(source_index)
        if not path.is_file():
            return set()
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    else:
        loaded = source_index

    # Keep GEDCOM token checks on exactly the same schema path as index-check.
    from .index_check import _normalise_entry, _raw_entries

    try:
        raw_entries = _raw_entries(loaded)
    except (TypeError, ValueError):
        return set()
    ids: set[str] = set()
    for raw, fallback_id in raw_entries:
        try:
            entry = _normalise_entry(raw, fallback_id)
        except ValueError:
            if fallback_id is not None:
                ids.add(str(fallback_id))
            continue
        if entry.get("id"):
            ids.add(str(entry["id"]))
    return ids


def parse_gedcom(
    source: str | bytes | Path,
    *,
    enforce_lf: bool = True,
    forbid_bom: bool = True,
    source_index: Any = None,
) -> GedcomDocument:
    """Parse and structurally validate a GEDCOM document.

    Malformed lines are represented by findings and skipped only for tree
    construction; they are never silently ignored.
    """

    if isinstance(source, str) and "\n" not in source and "\r" not in source:
        candidate = Path(source)
        try:
            if candidate.is_file():
                source = candidate
        except OSError:
            pass
    text, initial_issues = _coerce_bytes(source, forbid_bom=forbid_bom)
    if text.startswith("\ufeff"):
        if forbid_bom:
            initial_issues.append(GedcomIssue("bom", "UTF-8 BOM is forbidden", line=1))
        text = text[1:]
    issues = initial_issues
    if enforce_lf and ("\r\n" in text or "\r" in text):
        issues.append(GedcomIssue("crlf", "CRLF/CR line endings are forbidden; use LF", line=1))
    roots: list[GedcomLine] = []
    records: dict[str, GedcomLine] = {}
    stack: list[GedcomLine] = []
    previous_level: int | None = None
    refn_seen: dict[str, GedcomLine] = {}
    lines_for_pointer_check: list[GedcomLine] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        if not raw.strip():
            issues.append(GedcomIssue("malformed_line", "Blank GEDCOM lines are not valid records", "error", number))
            continue
        match = _LINE_RE.match(raw.strip())
        if not match:
            issues.append(GedcomIssue("malformed_line", f"Malformed GEDCOM line: {raw!r}", "error", number))
            previous_level = None
            continue
        level = int(match.group("level"))
        tag = match.group("tag").upper()
        value = (match.group("value") or "").strip()
        xref = match.group("xref")
        if previous_level is not None and level > previous_level + 1:
            issues.append(
                GedcomIssue(
                    "level_jump",
                    f"Level jump from {previous_level} to {level} exceeds +1",
                    "error",
                    number,
                )
            )
        line = GedcomLine(level, tag, value, xref, raw, number)
        while stack and stack[-1].level >= level:
            stack.pop()
        if stack:
            line.parent = stack[-1]
            stack[-1].children.append(line)
        else:
            roots.append(line)
        stack.append(line)
        previous_level = level
        if level == 0 and xref:
            if xref in records:
                issues.append(GedcomIssue("duplicate_xref", f"Duplicate xref {xref}", "error", number, xref))
            else:
                records[xref] = line
        if tag == "REFN":
            if not value:
                issues.append(GedcomIssue("invalid_refn", "REFN must not be empty", "error", number, xref))
            elif value in refn_seen:
                issues.append(
                    GedcomIssue(
                        "duplicate_refn",
                        f"REFN {value!r} is already used at line {refn_seen[value].number}",
                        "error",
                        number,
                        xref,
                    )
                )
            else:
                refn_seen[value] = line
        lines_for_pointer_check.append(line)
    document = GedcomDocument(text, roots, records, issues, source_index)
    _validate_structure(document, lines_for_pointer_check, enforce_lf=enforce_lf, forbid_bom=forbid_bom)
    return document


def _validate_structure(
    document: GedcomDocument,
    lines: list[GedcomLine],
    *,
    enforce_lf: bool,
    forbid_bom: bool,
) -> None:
    del enforce_lf, forbid_bom  # Encoding checks are completed by the parser.
    roots = document.roots
    head = next((root for root in roots if root.level == 0 and root.tag == "HEAD"), None)
    trailer = next((root for root in roots if root.level == 0 and root.tag == "TRLR"), None)
    if head is None:
        document.add_issue("missing_head", "Missing 0 HEAD record", line=1)
    if trailer is None:
        document.add_issue("missing_trailer", "Missing 0 TRLR record", line=len(document.text.splitlines()) or 1)
    if head is not None:
        char = head.child("CHAR")
        if char is None or char.value.upper() != "UTF-8":
            document.add_issue("missing_char_utf8", "HEAD must declare CHAR UTF-8", line=head)
        gedc = head.child("GEDC")
        vers = gedc.child("VERS") if gedc else None
        if vers is None or vers.value.strip() != "5.5.1":
            document.add_issue("invalid_gedc_version", "HEAD must declare GEDC VERS 5.5.1", line=head)
    for line in lines:
        if line.tag == "QUAY":
            try:
                quay = int(line.value)
            except ValueError:
                quay = -1
            if str(quay) != line.value.strip() or quay not in {0, 1, 2, 3}:
                document.add_issue("invalid_quay", "QUAY must be one of 0, 1, 2, 3", line=line)
        if line.tag == "DATE" and line.value and line.value != "?":
            parsed = parse_gedcom_date(line.value)
            if parsed.qualifier == "unparsed":
                document.add_issue("invalid_date", f"Unparsed DATE value: {line.value}", line=line)
            if parsed.ambiguous:
                document.add_issue(
                    "ambiguous_numeric_date",
                    f"Ambiguous numeric DATE value {line.value!r}: day and month are both <= 12 "
                    "(parsed day-first per FR/BE/NL convention; verify it is not month-first)",
                    severity="warning",
                    line=line,
                )
        if line.tag in {"DATE", "PLAC"} and line.parent is not None and line.parent.tag in {"INDI", "FAM"}:
            document.add_issue(
                "invalid_date_plac_nesting",
                f"{line.tag} must be beneath an event or fact, not directly beneath {line.parent.tag}",
                line=line,
            )
        pointer = line.value.strip()
        if line.tag in _POINTER_TAGS and _POINTER_RE.fullmatch(pointer):
            target = document.records.get(pointer)
            if target is None:
                document.add_issue("unresolved_pointer", f"{line.tag} points to missing {pointer}", line=line)
            elif target.tag != _POINTER_TAGS[line.tag]:
                document.add_issue(
                    "wrong_pointer_type",
                    f"{line.tag} expects { _POINTER_TAGS[line.tag] }, found {target.tag} at {pointer}",
                    line=line,
                )
        if "://" in line.value:
            for secret_name, pattern in _URL_SECRET_PATTERNS.items():
                if pattern.search(line.value):
                    document.add_issue(
                        "secret_in_url",
                        f"URL value may embed a secret ({secret_name}); strip tokens and credentials from source URLs",
                        severity="warning",
                        line=line,
                    )
                    break
    _check_reciprocal_links(document)
    referenced_sources = {
        line.value.strip()
        for line in lines
        if line.tag == "SOUR" and _POINTER_RE.fullmatch(line.value.strip())
    }
    for xref, record in document.records.items():
        if record.tag == "SOUR" and xref not in referenced_sources:
            document.add_issue(
                "orphan_source",
                f"SOUR record {xref} is not referenced by any SOUR pointer",
                severity="warning",
                line=record,
                xref=xref,
            )
    ids = _index_ids(document.source_index)
    if ids is not None:
        for line in lines:
            for token in _SOURCE_TOKEN_RE.findall(line.value):
                if token.upper() not in {value.upper() for value in ids}:
                    document.add_issue(
                        "unknown_source_token",
                        f"Source token {token} is absent from sources/INDEX.yaml",
                        line=line,
                    )
    document.issues.extend(legacy_compliance_warnings(document))


def _check_reciprocal_links(document: GedcomDocument) -> None:
    reported: set[tuple[str, str, str]] = set()

    def report(code: str, message: str, line: GedcomLine, key: tuple[str, str, str]) -> None:
        if key not in reported:
            reported.add(key)
            document.add_issue(code, message, line=line)

    for family_xref, family in document.records.items():
        if family.tag != "FAM":
            continue
        for tag in ("HUSB", "WIFE", "CHIL"):
            for link in family.children_named(tag):
                person = document.records.get(link.value)
                if person is None or person.tag != "INDI":
                    continue
                inverse = "FAMC" if tag == "CHIL" else "FAMS"
                if family_xref not in {item.value for item in person.children_named(inverse)}:
                    report(
                        "nonreciprocal_link",
                        f"{family_xref} {tag} {link.value} lacks reciprocal INDI {inverse}",
                        link,
                        (family_xref, link.value, inverse),
                    )
    for person_xref, person in document.records.items():
        if person.tag != "INDI":
            continue
        for inverse in ("FAMC", "FAMS"):
            for link in person.children_named(inverse):
                family = document.records.get(link.value)
                if family is None or family.tag != "FAM":
                    continue
                expected = "CHIL" if inverse == "FAMC" else None
                if expected:
                    present = person_xref in {item.value for item in family.children_named(expected)}
                else:
                    present = person_xref in {
                        item.value for tag in ("HUSB", "WIFE") for item in family.children_named(tag)
                    }
                if not present:
                    report(
                        "nonreciprocal_link",
                        f"{person_xref} {inverse} {link.value} lacks reciprocal FAM link",
                        link,
                        (person_xref, link.value, inverse),
                    )


_APPROXIMATE_QUALIFIERS = {"ABT", "BEF", "BET"}


_CONC_RAW_RE = re.compile(r"^[0-9]+[ \t]+CONC(?:[ \t](?P<value>.*))?$")


def _conc_split_space_issues(document: GedcomDocument) -> list[GedcomIssue]:
    """Warn when a ``CONC`` boundary splits a space.

    The parser strips line values, so the check runs on the raw text: a CONC
    line whose value starts with a space (extra separator space) or whose
    previous raw line ends with a space loses or doubles that space when the
    continuation is concatenated.  Strict ``conc_splits_utf8`` stays an error.
    """

    issues: list[GedcomIssue] = []
    lines = document.text.splitlines()
    for index in range(1, len(lines)):
        match = _CONC_RAW_RE.match(lines[index])
        if match is None:
            continue
        value = match.group("value") or ""
        previous = lines[index - 1]
        if value.startswith((" ", "\t")) or previous.endswith((" ", "\t")):
            issues.append(
                GedcomIssue(
                    "conc_splits_space",
                    f"CONC line {index + 1} splits a space across the continuation boundary; "
                    "keep spaces inside a single line value",
                    severity="warning",
                    line=index + 1,
                )
            )
    return issues


def legacy_compliance_warnings(document: GedcomDocument) -> list[GedcomIssue]:
    """Non-blocking warnings for legacy GEDCOM constructs.

    Covers lines over 255 characters, PLAC format heterogeneity, ``_SRC``
    directly on ``INDI``, ``_STAT`` under ``BIRT``, ``INDI`` without ``SEX``,
    ``TITL`` with unbalanced parentheses, duplicate level-1 ``SOUR`` values,
    ``QUAY 3`` placed on an ``ABT``/``BEF``/``BET`` date (source
    reliability contradicting date precision), and ``CONC`` lines splitting a
    space across the continuation boundary.
    """

    issues: list[GedcomIssue] = []
    lines = [line for root in document.roots for line in root.walk()]
    for line in lines:
        if len(line.raw) > 255:
            issues.append(
                GedcomIssue(
                    "line_too_long",
                    f"Line exceeds 255 characters ({len(line.raw)}); split the value with CONT/CONC",
                    "warning",
                    line=line.number,
                    xref=line.xref,
                )
            )
    plac_values = [line.value for line in lines if line.tag == "PLAC" and line.value.strip()]
    plac_formats = {("comma" if "," in value else "plain") for value in plac_values}
    if len(plac_values) >= 2 and len(plac_formats) > 1:
        issues.append(
            GedcomIssue(
                "plac_format_heterogeneity",
                "PLAC values mix comma-separated and plain formats; normalize to one hierarchy",
                "warning",
            )
        )
    for line in lines:
        if line.tag == "_SRC" and line.parent is not None and line.parent.tag == "INDI":
            issues.append(
                GedcomIssue(
                    "src_directly_on_indi",
                    "_SRC sits directly on INDI; cite a level-0 SOUR record instead",
                    "warning",
                    line=line.number,
                    xref=line.xref,
                )
            )
        if line.tag == "_STAT" and line.parent is not None and line.parent.tag == "BIRT":
            issues.append(
                GedcomIssue(
                    "stat_under_birt",
                    "_STAT under BIRT is a legacy extension; record the status as a NOTE",
                    "warning",
                    line=line.number,
                    xref=line.xref,
                )
            )
        if line.tag == "TITL" and line.value.count("(") != line.value.count(")"):
            issues.append(
                GedcomIssue(
                    "titl_unbalanced_parentheses",
                    f"TITL has unbalanced parentheses: {line.value!r}",
                    "warning",
                    line=line.number,
                    xref=line.xref,
                )
            )
    for xref, record in document.records.items():
        if record.tag == "INDI" and record.child("SEX") is None:
            issues.append(
                GedcomIssue(
                    "indi_missing_sex",
                    f"INDI {xref} has no SEX line",
                    "warning",
                    line=record.number,
                    xref=xref,
                )
            )
    for root in document.roots:
        sour_counts: dict[str, int] = {}
        for child in root.children:
            if child.tag == "SOUR":
                sour_counts[child.value] = sour_counts.get(child.value, 0) + 1
        for value, count in sour_counts.items():
            if count > 1:
                location = f"{root.tag} {root.xref or ''}".strip()
                issues.append(
                    GedcomIssue(
                        "duplicate_sour",
                        f"Duplicate level-1 SOUR {value!r} appears {count} times under {location}",
                        "warning",
                        line=root.number,
                        xref=root.xref,
                    )
                )
    for line in lines:
        if line.tag != "QUAY" or line.value.strip() != "3":
            continue
        approximate = False
        parent = line.parent
        if parent is not None and parent.tag == "DATE":
            approximate = parse_gedcom_date(parent.value).qualifier in _APPROXIMATE_QUALIFIERS
        else:
            event = parent
            while event is not None and event.tag not in _EVENT_TAGS and event.level > 0:
                event = event.parent
            if event is not None and event.tag in _EVENT_TAGS:
                approximate = any(
                    parse_gedcom_date(date_line.value).qualifier in _APPROXIMATE_QUALIFIERS
                    for date_line in event.children_named("DATE")
                )
        if approximate:
            issues.append(
                GedcomIssue(
                    "quay3_on_approximate_date",
                    "QUAY 3 (certain reliability) contradicts an ABT/BEF/BET date precision",
                    "warning",
                    line=line.number,
                    xref=line.xref,
                )
            )
    issues.extend(_conc_split_space_issues(document))
    return issues


def chronology_warnings(document: GedcomDocument, *, posthumous_days: int = 300) -> list[GedcomIssue]:
    """Flag clearly impossible event orderings, respecting GedcomDate bounds.

    Detects baptism before birth (``BAPM``/``CHR`` < ``BIRT``), burial or
    cremation before death (``BURI``/``CREM`` < ``DEAT``), and events clearly
    after death beyond the posthumous allowance.  A marriage is flagged as
    soon as it clearly postdates a spouse's death (no posthumous allowance:
    delayed transcription and posthumous marriages stay warnings).  A finding
    is only emitted when the date bounds make the ordering impossible;
    approximate or one-sided dates that cannot be ordered clearly are skipped.
    """

    issues: list[GedcomIssue] = []
    allowance = timedelta(days=int(posthumous_days))

    def _upper(value: GedcomDate | None) -> date | None:
        return date_bounds(value)[1] if value is not None else None

    def _lower(value: GedcomDate | None) -> date | None:
        return date_bounds(value)[0] if value is not None else None

    for xref, person in document.records.items():
        if person.tag != "INDI":
            continue
        birth = _event_date(person, "BIRT")
        baptism = _event_date(person, "BAPM") or _event_date(person, "CHR")
        death = _event_date(person, "DEAT")
        birth_lower, baptism_upper = _lower(birth), _upper(baptism)
        if birth_lower is not None and baptism_upper is not None and baptism_upper < birth_lower:
            issues.append(
                GedcomIssue(
                    "baptism_before_birth",
                    f"{_name(person) or xref} baptism clearly precedes birth",
                    "warning",
                    line=person.number,
                    xref=xref,
                )
            )
        death_lower = _lower(death)
        for tag in ("BURI", "CREM"):
            resting_upper = _upper(_event_date(person, tag))
            if death_lower is not None and resting_upper is not None and resting_upper < death_lower:
                issues.append(
                    GedcomIssue(
                        "burial_before_death",
                        f"{_name(person) or xref} {tag} clearly precedes death",
                        "warning",
                        line=person.number,
                        xref=xref,
                    )
                )
        death_upper = _upper(death)
        if death_upper is None:
            continue
        for event in person.children:
            if event.tag not in _EVENT_TAGS or event.tag in {"BIRT", "DEAT", "BURI", "CREM"}:
                continue
            date_line = event.child("DATE")
            if date_line is None:
                continue
            event_lower = _lower(parse_gedcom_date(date_line.value))
            if event_lower is not None and event_lower > death_upper + allowance:
                issues.append(
                    GedcomIssue(
                        "post_death_event",
                        f"{_name(person) or xref} {event.tag} is clearly after death beyond {posthumous_days} days",
                        "warning",
                        line=event.number,
                        xref=xref,
                    )
                )
    for family_xref, family in document.records.items():
        if family.tag != "FAM":
            continue
        marriage = _event_date(family, "MARR")
        marriage_lower = _lower(marriage)
        if marriage_lower is None:
            continue
        for role in ("HUSB", "WIFE"):
            for spouse_xref in _link_values(family, role):
                spouse = document.records.get(spouse_xref)
                if spouse is None or spouse.tag != "INDI":
                    continue
                spouse_death_upper = _upper(_event_date(spouse, "DEAT"))
                if spouse_death_upper is not None and marriage_lower > spouse_death_upper:
                    issues.append(
                        GedcomIssue(
                            "post_death_event",
                            f"MARR in {family_xref} is clearly after {role} {spouse_xref} death",
                            "warning",
                            line=family.number,
                            xref=family_xref,
                        )
                    )
    return issues


_DEATH_TAGS = ("DEAT", "BURI", "CREM")


def _confirmed_deceased(person: GedcomLine, reference: date) -> bool:
    """Return True only when a death/burial/cremation marker proves death.

    Privacy-conservative rules:

    - A ``DEAT``/``BURI``/``CREM`` event with a ``DATE`` child confirms death
      only when the parsed upper bound is known and not after ``reference``.
      ``AFT`` dates (lower bound only, e.g. ``DEAT AFT 1990``), future dates
      (e.g. ``DEAT 2099``), and unparsed dates never confirm death.
    - A ``DEAT`` event without a ``DATE`` child confirms death only for the
      standard ``1 DEAT Y`` form; ``1 DEAT N`` and a bare ``1 DEAT`` stay
      possibly living.
    """

    for tag in _DEATH_TAGS:
        for event in person.children_named(tag):
            date_line = event.child("DATE")
            if date_line is None:
                if tag == "DEAT" and event.value.strip().upper() == "Y":
                    return True
                continue
            parsed = parse_gedcom_date(date_line.value)
            if parsed.precision == "unknown":
                continue
            _, upper = date_bounds(parsed)
            if upper is not None and upper <= reference:
                return True
    return False


def possibly_living(
    document: GedcomDocument,
    *,
    living_cutoff_years: int = 110,
    today: date | None = None,
) -> list[GedcomIssue]:
    """Flag individuals who may still be living (non-blocking warning).

    An individual is skipped only when :func:`_confirmed_deceased` proves
    death.  Otherwise their latest known *life-event* date (direct event
    children of the INDI record — never ``CHAN``/``SOUR``/``NOTE`` metadata
    dates) is compared to the cutoff: flagged when it falls within
    ``living_cutoff_years`` of ``today`` (default 110), or when no parseable
    life-event date exists at all (privacy-conservative).  Future or
    open-ended death dates (``DEAT 2099``, ``DEAT AFT 1990``) never clear the
    flag.
    """

    reference = today if today is not None else date.today()
    try:
        cutoff = reference - timedelta(days=round(int(living_cutoff_years) * 365.2425))
    except OverflowError:
        cutoff = date.min
    issues: list[GedcomIssue] = []
    for xref, person in document.records.items():
        if person.tag != "INDI":
            continue
        if _confirmed_deceased(person, reference):
            continue
        latest: date | None = None
        for event in person.children:
            if event.tag not in _EVENT_TAGS:
                continue
            for date_line in event.children_named("DATE"):
                _, upper = date_bounds(parse_gedcom_date(date_line.value))
                if upper is not None and (latest is None or upper > latest):
                    latest = upper
        name = _name(person) or xref
        if latest is None:
            issues.append(
                GedcomIssue(
                    "possibly_living",
                    f"{name} has no confirmed death and no parseable life-event date; treat as possibly living",
                    "warning",
                    line=person.number,
                    xref=xref,
                )
            )
        elif latest >= cutoff:
            issues.append(
                GedcomIssue(
                    "possibly_living",
                    f"{name} has no confirmed death and a latest life-event date {latest.isoformat()} within "
                    f"{living_cutoff_years} years; treat as possibly living",
                    "warning",
                    line=person.number,
                    xref=xref,
                )
            )
    return issues


_STALE_UNCERTAINTY_RE = re.compile(
    r"(\bABT\b|\bBET\b|\bcirca\b|\babout\b|\bapprox(?:imately)?\b|\bprobably\b|\bperhaps\b|\bmaybe\b"
    r"|\bdoute\b|\bdoubt\b|\buncertain\b|\bincertitude\b|\benviron\b|\bobsolete\b|\?)",
    re.IGNORECASE,
)


def _has_exact_quay3_event(record: GedcomLine) -> bool:
    """True when the record has an event with an exact date and a QUAY 3 citation."""

    for event in record.children:
        if event.tag not in _EVENT_TAGS:
            continue
        date_line = event.child("DATE")
        if date_line is None or parse_gedcom_date(date_line.value).precision != "exact":
            continue
        for line in event.walk():
            if line is not event and line.tag == "QUAY" and line.value.strip() == "3":
                return True
    return False


def lint_stale(document: GedcomDocument) -> list[GedcomIssue]:
    """Find INDI/FAM notes still expressing uncertainty despite an exact QUAY 3 event.

    Read-only: the document is never modified.  A note mentioning ``ABT``,
    ``BET``, doubt, or obsolete uncertainty is stale when the same record
    already carries an event with an exact date cited at ``QUAY 3``.
    """

    issues: list[GedcomIssue] = []
    for xref, record in document.records.items():
        if record.tag not in {"INDI", "FAM"}:
            continue
        if not _has_exact_quay3_event(record):
            continue
        for line in record.walk():
            if line is record or line.tag not in {"NOTE", "CONT", "CONC"}:
                continue
            if _STALE_UNCERTAINTY_RE.search(line.value):
                issues.append(
                    GedcomIssue(
                        "stale_uncertainty_note",
                        f"Note still mentions uncertainty although {xref} has an exact QUAY 3 event: "
                        f"{line.value[:80]!r}",
                        "warning",
                        line=line.number,
                        xref=xref,
                    )
                )
    return issues


def _surname(record: GedcomLine) -> str:
    name_line = record.child("NAME")
    if name_line is None:
        return ""
    match = re.search(r"/([^/]+)/", name_line.value)
    if match:
        return match.group(1).strip()
    parts = _name(record).split()
    return parts[-1] if parts else ""


def stats(document: GedcomDocument) -> dict[str, Any]:
    """Read-only tree statistics: components, ID gaps, and completeness.

    Reports connected-component count and largest size over individuals linked
    through families, numeric ID gaps for ``I``/``F``/``S``-style xrefs, and
    completeness counts (NAME + SEX + dated BIRT) by generation and by branch
    (root-ancestor surname).
    """

    individuals = {xref: record for xref, record in document.records.items() if record.tag == "INDI"}
    families = {xref: record for xref, record in document.records.items() if record.tag == "FAM"}

    parent: dict[str, str] = {xref: xref for xref in individuals}

    def find(xref: str) -> str:
        while parent[xref] != xref:
            parent[xref] = parent[parent[xref]]
            xref = parent[xref]
        return xref

    children_of: dict[str, set[str]] = defaultdict(set)
    parents_of: dict[str, set[str]] = defaultdict(set)
    for family in families.values():
        members = [
            value
            for tag in ("HUSB", "WIFE", "CHIL")
            for value in _link_values(family, tag)
            if value in individuals
        ]
        for member in members[1:]:
            root_a, root_b = find(members[0]), find(member)
            if root_a != root_b:
                parent[root_a] = root_b
        parents = [value for tag in ("HUSB", "WIFE") for value in _link_values(family, tag) if value in individuals]
        for child in (value for value in _link_values(family, "CHIL") if value in individuals):
            parents_of[child].update(parents)
            for ancestor in parents:
                children_of[ancestor].add(child)

    components: dict[str, list[str]] = defaultdict(list)
    for xref in individuals:
        components[find(xref)].append(xref)
    component_sizes = sorted((len(members) for members in components.values()), reverse=True)

    id_groups: dict[str, list[int]] = defaultdict(list)
    for xref in document.records:
        match = re.fullmatch(r"@([A-Za-z]+)(\d+)@", xref)
        if match:
            id_groups[match.group(1).upper()].append(int(match.group(2)))
    id_gaps: dict[str, Any] = {}
    for prefix, numbers in sorted(id_groups.items()):
        unique = sorted(set(numbers))
        missing = [number for number in range(unique[0], unique[-1] + 1) if number not in set(unique)] if unique else []
        id_gaps[prefix] = {
            "count": len(unique),
            "min": unique[0] if unique else None,
            "max": unique[-1] if unique else None,
            "gaps": missing,
        }

    generation: dict[str, int] = {}
    branches: dict[str, set[str]] = defaultdict(set)
    queue: deque[str] = deque()
    for xref in individuals:
        if parents_of.get(xref):
            continue
        generation[xref] = 0
        branches[xref].add(_surname(individuals[xref]) or xref)
        queue.append(xref)
    while queue:
        current = queue.popleft()
        for child in children_of.get(current, ()):
            branches[child].update(branches[current])
            if child in generation:
                continue
            generation[child] = generation[current] + 1
            queue.append(child)

    def _is_complete(record: GedcomLine) -> bool:
        if record.child("NAME") is None or record.child("SEX") is None:
            return False
        birth = record.child("BIRT")
        date_line = birth.child("DATE") if birth is not None else None
        if date_line is None:
            return False
        return parse_gedcom_date(date_line.value).precision != "unknown"

    by_generation: dict[str, dict[str, int]] = defaultdict(lambda: {"count": 0, "complete": 0})
    by_branch: dict[str, dict[str, int]] = defaultdict(lambda: {"count": 0, "complete": 0})
    for xref, record in individuals.items():
        complete = int(_is_complete(record))
        generation_key = str(generation[xref]) if xref in generation else "unconnected"
        by_generation[generation_key]["count"] += 1
        by_generation[generation_key]["complete"] += complete
        for label in branches.get(xref) or {"unbranched"}:
            by_branch[label]["count"] += 1
            by_branch[label]["complete"] += complete

    return {
        "individuals": len(individuals),
        "families": len(families),
        "sources": sum(1 for record in document.records.values() if record.tag == "SOUR"),
        "connected_components": len(components),
        "largest_component": component_sizes[0] if component_sizes else 0,
        "component_sizes": component_sizes,
        "id_gaps": id_gaps,
        "by_generation": {key: by_generation[key] for key in sorted(by_generation)},
        "by_branch": {key: by_branch[key] for key in sorted(by_branch)},
    }


def read_gedcom(path: str | Path, **options: Any) -> GedcomDocument:
    """Read a GEDCOM file as bytes so encoding and BOM checks are real."""

    return parse_gedcom(Path(path), **options)


def gedcom_check(source: str | bytes | Path | GedcomDocument, **options: Any) -> GedcomReport:
    document = source if isinstance(source, GedcomDocument) else parse_gedcom(source, **options)
    return document.check()


def _event_date(record: GedcomLine, event_tag: str) -> GedcomDate | None:
    event = record.child(event_tag)
    if event is None:
        return None
    date_line = event.child("DATE")
    return parse_gedcom_date(date_line.value) if date_line is not None else None


def _first_parsed_date(record: GedcomLine, tags: tuple[str, ...]) -> GedcomDate | None:
    for tag in tags:
        parsed = _event_date(record, tag)
        if parsed is not None and parsed.precision != "unknown":
            return parsed
    return None


def _birth_date(record: GedcomLine) -> GedcomDate | None:
    """Birth date with parochial fallbacks: ``BIRT``, else ``BAPM``, else ``CHR``."""

    return _first_parsed_date(record, ("BIRT", "BAPM", "CHR"))


def _death_date(record: GedcomLine) -> GedcomDate | None:
    """Death date with parochial fallbacks: ``DEAT``, else ``BURI``, else ``CREM``."""

    return _first_parsed_date(record, ("DEAT", "BURI", "CREM"))


def _name(record: GedcomLine) -> str:
    line = record.child("NAME")
    if line is None:
        return ""
    return re.sub(r"\s+", " ", line.value.replace("/", " ")).strip()


_NAME_FOLD_TABLE = str.maketrans(
    {
        "œ": "oe",
        "Œ": "OE",
        "æ": "ae",
        "Æ": "AE",
        "ß": "ss",
        "ẞ": "SS",
        "ø": "o",
        "Ø": "O",
        "ł": "l",
        "Ł": "L",
        "đ": "d",
        "Đ": "D",
    }
)


def _normalise_name(value: str) -> str:
    # Non-NFD Latin letters (ligatures, ø, ł, đ, ß) have no Unicode
    # decomposition, so fold them through an explicit table first.
    decomposed = unicodedata.normalize("NFKD", value.translate(_NAME_FOLD_TABLE))
    ascii_value = "".join(char for char in decomposed if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]", "", ascii_value.lower())


def _record_sex(record: GedcomLine) -> str:
    line = record.child("SEX")
    return line.value.upper() if line else ""


def _link_values(record: GedcomLine, tag: str) -> list[str]:
    return [line.value for line in record.children_named(tag) if _POINTER_RE.fullmatch(line.value)]


def _parents(document: GedcomDocument, person: GedcomLine) -> list[tuple[str, GedcomLine]]:
    result: list[tuple[str, GedcomLine]] = []
    seen: set[tuple[str, str]] = set()
    for family_xref in _link_values(person, "FAMC"):
        family = document.records.get(family_xref)
        if family is None or family.tag != "FAM":
            continue
        for role in ("HUSB", "WIFE"):
            for parent_xref in _link_values(family, role):
                key = (role, parent_xref)
                if key in seen:
                    continue
                seen.add(key)
                parent = document.records.get(parent_xref)
                if parent is not None and parent.tag == "INDI":
                    result.append((role, parent))
    return result


_EXCLUDED_PEDI = {"ADOPTED", "FOSTER"}
_SKIPPED_FAMC_STAT = {"CHALLENGED", "DISPROVEN"}


def _famc_pedi_and_stat(person: GedcomLine, family_xref: str) -> tuple[str, str]:
    """Return the ``(PEDI, STAT)`` subtag values of the FAMC line to *family_xref*."""

    for link in person.children_named("FAMC"):
        if link.value.strip() != family_xref:
            continue
        pedi = link.child("PEDI")
        stat = link.child("STAT")
        return (
            pedi.value.strip().upper() if pedi is not None else "",
            stat.value.strip().upper() if stat is not None else "",
        )
    return "", ""


def _adop_links_family(person: GedcomLine, family_xref: str) -> bool:
    """True when an ``ADOP`` event on *person* carries a FAMC child to *family_xref*."""

    for event in person.children_named("ADOP"):
        for link in event.children_named("FAMC"):
            if link.value.strip() == family_xref:
                return True
    return False


def _biological_parents(
    document: GedcomDocument, person: GedcomLine
) -> list[tuple[str, GedcomLine, str]]:
    """Return deduplicated ``(role, parent, family_xref)`` biological parent links.

    Links explicitly marked as non-biological or contested are excluded:
    ``PEDI=adopted``/``PEDI=foster``, ``ADOP``-linked families, and
    ``FAMC.STAT`` of ``CHALLENGED``/``DISPROVEN`` never produce biological
    findings (no false ``invalid_parent_age`` / ``parent_death_before_birth``).
    """

    result: list[tuple[str, GedcomLine, str]] = []
    seen: set[tuple[str, str]] = set()
    for family_xref in _link_values(person, "FAMC"):
        family = document.records.get(family_xref)
        if family is None or family.tag != "FAM":
            continue
        pedi, stat = _famc_pedi_and_stat(person, family_xref)
        if pedi in _EXCLUDED_PEDI or stat in _SKIPPED_FAMC_STAT:
            continue
        if _adop_links_family(person, family_xref):
            continue
        for role in ("HUSB", "WIFE"):
            for parent_xref in _link_values(family, role):
                key = (role, parent_xref)
                if key in seen:
                    continue
                seen.add(key)
                parent = document.records.get(parent_xref)
                if parent is not None and parent.tag == "INDI":
                    result.append((role, parent, family_xref))
    return result


def _age_finding(
    document: GedcomDocument,
    person: GedcomLine,
    birth: GedcomDate,
    event: GedcomDate,
    *,
    minimum_age: int,
    maximum_age: int,
    code: str,
    event_name: str,
    over_severity: str | None = None,
) -> None:
    minimum_days, maximum_days = age_range_days(birth, event)
    minimum_threshold = round(minimum_age * 365.2425)
    maximum_threshold = round(maximum_age * 365.2425)
    approximate = birth.precision != "exact" or event.precision != "exact"
    if maximum_days is not None and maximum_days < minimum_threshold:
        document.add_issue(
            code,
            f"{_name(person) or person.xref} may be too young at {event_name}: "
            f"maximum age {maximum_days / 365.2425:.1f}",
            severity="warning" if approximate else "error",
            line=person,
            xref=person.xref,
            approximate=approximate,
            minimum_age_days=minimum_days,
            maximum_age_days=maximum_days,
        )
    elif (
        minimum_days is not None
        and maximum_days is not None
        and minimum_days < minimum_threshold <= maximum_days
    ):
        document.add_issue(
            code + "_possible",
            f"{_name(person) or person.xref} has an uncertain age at {event_name}",
            severity="warning",
            line=person,
            xref=person.xref,
            approximate=True,
        )
    if minimum_days is not None and minimum_days > maximum_threshold:
        document.add_issue(
            "age_over_threshold",
            f"{_name(person) or person.xref} exceeds {maximum_age} years at {event_name}",
            severity=over_severity or ("warning" if approximate else "error"),
            line=person,
            xref=person.xref,
            approximate=approximate,
        )


def _check_death_before_birth(
    document: GedcomDocument,
    person: GedcomLine,
    birth: GedcomDate,
    death: GedcomDate,
    *,
    posthumous_days: int,
    parent: bool = False,
) -> None:
    birth_lower, _ = date_bounds(birth)
    _, death_upper = date_bounds(death)
    if birth_lower is None or death_upper is None:
        return
    allowance = timedelta(days=posthumous_days if parent else 0)
    if birth_lower > death_upper + allowance:
        approximate = birth.precision != "exact" or death.precision != "exact"
        document.add_issue(
            "parent_death_before_birth" if parent else "birth_after_death",
            f"{_name(person) or person.xref} birth is after death beyond the allowed interval",
            severity="warning" if approximate else "error",
            line=person,
            xref=person.xref,
            approximate=approximate,
        )


def biological_audit(document: GedcomDocument, **thresholds: Any) -> list[GedcomIssue]:
    """Audit biological consistency using ranges, never a BET lower bound only.

    Parent rules are sex-aware: the mother (``WIFE`` role) allows a same-day
    death (childbirth, ``posthumous_days_mother=0``) and flags late maternity
    above ``max_mother_age`` as a warning only; the father (``HUSB`` role) keeps
    the ``posthumous_days_father`` allowance (a legacy explicit
    ``posthumous_days`` drives it) and ``max_father_age``.  Links marked
    ``PEDI=adopted``/``foster``, ``ADOP``-linked, or ``FAMC.STAT``
    ``CHALLENGED``/``DISPROVEN`` are excluded from biological checks.
    """

    max_age = int(thresholds.get("max_age", 120))
    min_parent_age = int(thresholds.get("min_parent_age", 12))
    min_marriage_age = int(thresholds.get("min_marriage_age", min_parent_age))
    posthumous_days = int(thresholds.get("posthumous_days", 300))
    if "posthumous_days_father" in thresholds:
        posthumous_days_father = int(thresholds["posthumous_days_father"])
    elif "posthumous_days" in thresholds:
        # Legacy explicit key honored for the father allowance.
        posthumous_days_father = posthumous_days
    else:
        posthumous_days_father = 300
    posthumous_days_mother = int(thresholds.get("posthumous_days_mother", 0))
    max_mother_age = int(thresholds.get("max_mother_age", 55))
    max_father_age = int(thresholds.get("max_father_age", 85))
    before = len(document.issues)
    individuals = {xref: record for xref, record in document.records.items() if record.tag == "INDI"}
    for xref, person in individuals.items():
        birth = _birth_date(person)
        death = _death_date(person)
        if birth and death:
            _check_death_before_birth(document, person, birth, death, posthumous_days=posthumous_days)
            _age_finding(
                document,
                person,
                birth,
                death,
                minimum_age=0,
                maximum_age=max_age,
                code="invalid_age_at_death",
                event_name="death",
            )
        for role, parent, _family_xref in _biological_parents(document, person):
            if not birth:
                continue
            is_mother = role == "WIFE"
            parent_birth = _birth_date(parent)
            parent_death = _death_date(parent)
            if parent_birth:
                _age_finding(
                    document,
                    parent,
                    parent_birth,
                    birth,
                    minimum_age=min_parent_age,
                    maximum_age=max_mother_age if is_mother else max_father_age,
                    code="invalid_parent_age",
                    event_name=f"childbirth ({role})",
                    over_severity="warning",
                )
            if parent_death:
                _check_death_before_birth(
                    document,
                    parent,
                    birth,
                    parent_death,
                    posthumous_days=posthumous_days_mother if is_mother else posthumous_days_father,
                    parent=True,
                )
    for family_xref, family in document.records.items():
        if family.tag != "FAM":
            continue
        marriage = _event_date(family, "MARR")
        if not marriage:
            continue
        for role in ("HUSB", "WIFE"):
            for partner_xref in _link_values(family, role):
                partner = individuals.get(partner_xref)
                if partner is None:
                    continue
                birth = _event_date(partner, "BIRT")
                if birth:
                    _age_finding(
                        document,
                        partner,
                        birth,
                        marriage,
                        minimum_age=min_marriage_age,
                        maximum_age=max_age,
                        code="invalid_marriage_age",
                        event_name="marriage",
                    )
        husbands = set(_link_values(family, "HUSB"))
        wives = set(_link_values(family, "WIFE"))
        if husbands & wives:
            document.add_issue("implex", f"Same person is both HUSB and WIFE in {family_xref}", line=family)
    _audit_duplicates(document, individuals, thresholds.get("phonetic_variants", {}))
    _audit_implex(document, individuals)
    document.issues.extend(chronology_warnings(document, posthumous_days=posthumous_days))
    today = thresholds.get("today")
    document.issues.extend(
        possibly_living(
            document,
            living_cutoff_years=int(thresholds.get("living_cutoff_years", 110)),
            today=today if isinstance(today, date) else None,
        )
    )
    return document.issues[before:]


def _parent_xrefs(document: GedcomDocument, person: GedcomLine) -> set[str]:
    """All HUSB/WIFE xrefs of the person's FAMC families (unresolved links included)."""

    xrefs: set[str] = set()
    for family_xref in _link_values(person, "FAMC"):
        family = document.records.get(family_xref)
        if family is None or family.tag != "FAM":
            continue
        for role in ("HUSB", "WIFE"):
            xrefs.update(_link_values(family, role))
    return xrefs


def _audit_duplicates(
    document: GedcomDocument,
    individuals: dict[str, GedcomLine],
    phonetic_variants: Mapping[str, Any],
) -> None:
    phonetic_variants = phonetic_variants or {}

    def variant_key(value: str) -> str:
        normalized = _normalise_name(value)
        for canonical, alternatives in phonetic_variants.items():
            values = alternatives if isinstance(alternatives, (list, tuple, set)) else [alternatives]
            for alternative in [canonical, *values]:
                alternative_key = _normalise_name(str(alternative))
                if alternative_key and (normalized == alternative_key or normalized.endswith(alternative_key)):
                    suffix = normalized[:-len(alternative_key)] if normalized.endswith(alternative_key) else ""
                    return suffix + _normalise_name(str(canonical))
        return normalized

    groups: dict[str, list[GedcomLine]] = defaultdict(list)
    for person in individuals.values():
        name = variant_key(_name(person))
        if name:
            groups[name].append(person)
    for name, people in groups.items():
        if len(people) < 2:
            continue
        by_birth: dict[str, list[GedcomLine]] = defaultdict(list)
        for person in people:
            birth = _event_date(person, "BIRT")
            by_birth[birth.raw if birth else ""].append(person)
        for birth_raw, matches in by_birth.items():
            if len(matches) > 1:
                first = matches[0]
                first_sex = _record_sex(first)
                first_parents = _parent_xrefs(document, first)
                first_death = _death_date(first)
                for person in matches[1:]:
                    sex = _record_sex(person)
                    # Explicitly different sexes are never duplicates.
                    if {first_sex, sex} == {"M", "F"}:
                        if birth_raw:
                            document.add_issue(
                                "homonym",
                                f"Possible homonym: {_name(person)!r} born {birth_raw} has a different sex",
                                severity="warning",
                                line=person,
                                xref=person.xref,
                                name=name,
                            )
                        continue
                    if birth_raw:
                        document.add_issue(
                            "duplicate_individual",
                            f"Possible duplicate: {_name(person)!r} with birth {birth_raw}",
                            severity="warning",
                            line=person,
                            xref=person.xref,
                            name=name,
                        )
                        continue
                    # Unknown birth: only flag a duplicate when the sex matches
                    # AND a parent xref or a known death date is shared.
                    sex_matches = sex == first_sex
                    shared_parent = bool(first_parents & _parent_xrefs(document, person))
                    death = _death_date(person)
                    shared_death = bool(
                        first_death is not None
                        and death is not None
                        and first_death.raw
                        and first_death.raw == death.raw
                    )
                    if sex_matches and (shared_parent or shared_death):
                        document.add_issue(
                            "duplicate_individual",
                            f"Possible duplicate: {_name(person)!r} with unknown birth, "
                            "matching sex and shared parent or death evidence",
                            severity="warning",
                            line=person,
                            xref=person.xref,
                            name=name,
                        )
                    else:
                        document.add_issue(
                            "homonym",
                            f"Possible homonym: {_name(person)!r} with unknown birth and no "
                            "corroborating parent or death evidence",
                            severity="warning",
                            line=person,
                            xref=person.xref,
                            name=name,
                        )
            elif len(people) > 1:
                for person in matches:
                    document.add_issue(
                        "homonym",
                        f"Possible homonym: {_name(person)!r} has a distinct birth value {birth_raw or 'unknown'}",
                        severity="warning",
                        line=person,
                        xref=person.xref,
                        name=name,
                    )


def _tarjan_scc(graph: Mapping[str, list[str]]) -> list[list[str]]:
    """Iterative Tarjan strongly-connected-components (no recursion limit)."""

    index_of: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    sccs: list[list[str]] = []
    counter = 0
    for root in graph:
        if root in index_of:
            continue
        work: list[tuple[str, int]] = [(root, 0)]
        while work:
            node, child_index = work[-1]
            if child_index == 0 and node not in index_of:
                index_of[node] = lowlink[node] = counter
                counter += 1
                stack.append(node)
                on_stack.add(node)
            children = graph.get(node, ())
            descended = False
            while child_index < len(children):
                child = children[child_index]
                child_index += 1
                if child not in index_of:
                    work[-1] = (node, child_index)
                    work.append((child, 0))
                    descended = True
                    break
                if child in on_stack:
                    lowlink[node] = min(lowlink[node], index_of[child])
            if descended:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                lowlink[parent] = min(lowlink[parent], lowlink[node])
            if lowlink[node] == index_of[node]:
                scc: list[str] = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    scc.append(member)
                    if member == node:
                        break
                sccs.append(scc)
    return sccs


def _audit_implex(document: GedcomDocument, individuals: dict[str, GedcomLine], *, max_depth: int = 12) -> None:
    """Flag ancestor cycles (Tarjan SCC) and implex in polynomial time.

    The directed graph is ``person -> biological parents``.  Cycles are
    reported once per strongly-connected component (or self-loop).  Implex is
    counted with a bounded layer-by-layer DP per root: each ancestor's way
    count is capped at 2 and each node is re-expanded at most once, so deeply
    inbred pedigrees stay polynomial instead of enumerating exponential paths.
    An ancestor is reported once per ``(root, ancestor)`` only when at least
    two distinct child lines converge on it, so a great-grandparent above an
    already-reported grandparent does not spam.
    """

    graph: dict[str, list[str]] = {}
    for xref, person in individuals.items():
        edges: list[str] = []
        seen: set[str] = set()
        for _role, parent, _family_xref in _biological_parents(document, person):
            parent_xref = parent.xref or ""
            if parent_xref and parent_xref in individuals and parent_xref not in seen:
                seen.add(parent_xref)
                edges.append(parent_xref)
        graph[xref] = edges

    cycle_nodes: set[str] = set()
    for scc in _tarjan_scc(graph):
        if len(scc) > 1:
            cycle_nodes.update(scc)
            document.add_issue(
                "implex",
                f"Ancestor cycle detected among {sorted(scc)}",
                severity="warning",
                line=individuals.get(scc[0]),
                xref=scc[0],
                members=sorted(scc),
            )
    for xref, edges in graph.items():
        if xref in edges and xref not in cycle_nodes:
            cycle_nodes.add(xref)
            document.add_issue(
                "implex",
                f"Ancestor cycle: {xref} is its own ancestor",
                severity="warning",
                line=individuals.get(xref),
                xref=xref,
            )

    reported: set[tuple[str, str]] = set()
    for root in graph:
        if root in cycle_nodes:
            continue
        ways: dict[str, int] = {root: 1}
        depth: dict[str, int] = {root: 0}
        contributing: dict[str, set[str]] = defaultdict(set)
        expanded: dict[str, int] = {}
        queue: deque[str] = deque([root])
        while queue:
            node = queue.popleft()
            if depth.get(node, 0) >= max_depth:
                continue
            previous = expanded.get(node, 0)
            current = ways[node]
            if current <= previous:
                continue
            expanded[node] = current
            delta = current - previous
            for parent in graph.get(node, ()):
                if parent in cycle_nodes:
                    continue
                contributing[parent].add(node)
                if parent not in ways:
                    depth[parent] = depth[node] + 1
                    ways[parent] = min(2, delta)
                    queue.append(parent)
                else:
                    new_count = min(2, ways[parent] + delta)
                    if new_count > ways[parent]:
                        ways[parent] = new_count
                        queue.append(parent)
        for ancestor, count in ways.items():
            if ancestor == root or count < 2 or len(contributing.get(ancestor, ())) < 2:
                continue
            key = (root, ancestor)
            if key in reported:
                continue
            reported.add(key)
            document.add_issue(
                "implex",
                f"Ancestor {ancestor} is reached through multiple paths from {root}",
                severity="warning",
                line=individuals.get(ancestor),
                xref=ancestor,
                root=root,
            )


def _json_date(value: GedcomDate | None) -> dict[str, Any] | None:
    if value is None:
        return None
    lower, upper = date_bounds(value)
    return {
        "raw": value.raw,
        "precision": value.precision,
        "qualifier": value.qualifier,
        "start": list(value.start) if value.start else None,
        "end": list(value.end) if value.end else None,
        "lower": lower.isoformat() if lower else None,
        "upper": upper.isoformat() if upper else None,
    }


def _source_citations(record: GedcomLine) -> list[dict[str, Any]]:
    citations: list[dict[str, Any]] = []
    for line in record.walk():
        if line is record or line.tag != "SOUR":
            continue
        quay_line = line.child("QUAY")
        quay: int | None = None
        if quay_line is not None:
            try:
                quay = int(quay_line.value)
            except ValueError:
                quay = None
        citations.append({"id": line.value, "quay": quay})
    return citations


def _summary(record: GedcomLine) -> dict[str, Any]:
    birth = _event_date(record, "BIRT")
    death = _event_date(record, "DEAT")
    name = _name(record)
    unknown = int(not name) + int(birth is None or birth.precision == "unknown") + int(
        death is None or death.precision == "unknown"
    )
    unknown += sum(1 for line in record.walk() if line.value.strip() in {"?", "UNKNOWN"})
    return {
        "id": (record.xref or "").strip("@"),
        "xref": record.xref,
        "name": name,
        "names": [line.value for line in record.children_named("NAME")],
        "sex": _record_sex(record),
        "birth": _json_date(birth),
        "death": _json_date(death),
        "famc": _link_values(record, "FAMC"),
        "fams": _link_values(record, "FAMS"),
        "FAMC": _link_values(record, "FAMC"),
        "FAMS": _link_values(record, "FAMS"),
        "sources": _source_citations(record),
        "unknown_count": unknown,
        "[?]": unknown,
    }


def _search_fields(record: GedcomLine) -> dict[str, str]:
    summary = _summary(record)
    places = [line.value for line in record.walk() if line.tag == "PLAC"]
    notes = [line.value for line in record.walk() if line.tag in {"NOTE", "CONT", "CONC"}]
    return {
        "id": record.xref or "",
        "name": " ".join(summary["names"]),
        "sex": summary["sex"],
        "birth": (summary["birth"] or {}).get("raw", ""),
        "death": (summary["death"] or {}).get("raw", ""),
        "place": " ".join(places),
        "sources": " ".join(item["id"] for item in summary["sources"]),
        "notes": " ".join(notes),
        "refn": " ".join(line.value for line in record.walk() if line.tag == "REFN"),
    }


def _fuzzy_score(needle: str, haystack: str) -> float:
    if not needle:
        return 100.0
    if not haystack:
        return 0.0
    if needle in haystack:
        return 100.0
    # partial_ratio("marie", "m") is a misleading 100.  Short fields use
    # full-sequence similarity; normal names retain fuzzy substring matching.
    if len(needle) < 4 or len(haystack) < 4:
        return SequenceMatcher(None, needle, haystack).ratio() * 100
    try:
        from rapidfuzz.fuzz import partial_ratio
    except ImportError:
        return SequenceMatcher(None, needle, haystack).ratio() * 100
    return float(partial_ratio(needle, haystack))


def query_document(
    document: GedcomDocument,
    text: str,
    mode: str = "fuzzy",
    max_results: int = 15,
    offset: int = 0,
    fields: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Return a compact, stable, paginated individual search result."""

    if mode not in {"fuzzy", "exact"}:
        raise ValueError("mode must be 'fuzzy' or 'exact'")
    if max_results < 1 or max_results > 100:
        raise ValueError("max_results must be between 1 and 100")
    if offset < 0:
        raise ValueError("offset must be non-negative")
    needle = text.casefold().strip()
    selected_fields = (
        {field.strip().lower() for field in (fields.split(",") if isinstance(fields, str) else fields)}
        if fields
        else None
    )
    matches: list[tuple[float, str, dict[str, Any]]] = []
    for xref, record in document.records.items():
        if record.tag != "INDI":
            continue
        values = _search_fields(record)
        if selected_fields is not None:
            values = {key: value for key, value in values.items() if key in selected_fields}
        if not needle:
            score = 100.0
        elif mode == "exact":
            score = 100.0 if any(needle in value.casefold() for value in values.values()) else 0.0
        else:
            score = max((_fuzzy_score(needle, value.casefold()) for value in values.values()), default=0.0)
            # Accent- and ligature-insensitive name matching (œ/æ/ß/ø/ł/đ fold).
            normalized_needle = _normalise_name(text)
            normalized_name = _normalise_name(values.get("name", ""))
            if normalized_needle and normalized_name:
                score = max(score, _fuzzy_score(normalized_needle, normalized_name))
        if score >= (1.0 if mode == "exact" else 60.0):
            summary = _summary(record)
            summary["score"] = round(score, 2)
            matches.append((score, xref, summary))
    matches.sort(key=lambda item: (-item[0], item[1]))
    total = len(matches)
    page = [item[2] for item in matches[offset : offset + max_results]]
    return {
        "query": text,
        "mode": mode,
        "total": total,
        "offset": offset,
        "limit": max_results,
        "count": len(page),
        "has_more": offset + len(page) < total,
        "results": page,
    }


def query(
    source: str | bytes | Path | GedcomDocument | GedcomModel | None = None,
    text: str = "",
    mode: str = "fuzzy",
    max_results: int = 15,
    offset: int = 0,
    fields: list[str] | tuple[str, ...] | None = None,
    **options: Any,
) -> dict[str, Any]:
    """Query a document/model/source, with optional keyword source inputs."""

    supplied = options.pop("gedcom_text", options.pop("gedcom_path", options.pop("document", None)))
    if supplied is not None:
        if source is not None and not text:
            text = str(source)
        source = supplied
    if source is None:
        raise ValueError("A GEDCOM document, text, or path is required for query")
    if isinstance(source, GedcomModel):
        document = source.document
    elif isinstance(source, GedcomDocument):
        document = source
    else:
        document = parse_gedcom(source, **options)
    return query_document(document, text, mode, max_results, offset, fields)


query_gedcom = query


def _flatten_record(record: GedcomLine) -> dict[str, Any]:
    flattened: dict[str, Any] = {}

    def visit(line: GedcomLine, prefix: str) -> None:
        path = f"{prefix}/{line.tag}" if prefix else line.tag
        if line.value or not line.children:
            if path in flattened:
                previous = flattened[path]
                flattened[path] = [*previous, line.value] if isinstance(previous, list) else [previous, line.value]
            else:
                flattened[path] = line.value
        for child in line.children:
            visit(child, path)

    for child in record.children:
        visit(child, "")
    return flattened


def semantic_diff(gedcom_a_text: str | bytes | Path, gedcom_b_text: str | bytes | Path) -> dict[str, Any]:
    """Compare records by xref and report field-level additions/removals."""

    left = parse_gedcom(gedcom_a_text)
    right = parse_gedcom(gedcom_b_text)
    added = sorted(set(right.records) - set(left.records))
    removed = sorted(set(left.records) - set(right.records))
    modified: dict[str, Any] = {}
    for xref in sorted(set(left.records) & set(right.records)):
        before = _flatten_record(left.records[xref])
        after = _flatten_record(right.records[xref])
        fields: dict[str, Any] = {}
        for path in sorted(set(before) | set(after)):
            if before.get(path) != after.get(path):
                fields[path] = {"before": before.get(path), "after": after.get(path)}
        if fields or left.records[xref].tag != right.records[xref].tag:
            modified[xref] = {
                "before_tag": left.records[xref].tag,
                "after_tag": right.records[xref].tag,
                "fields": fields,
            }
    return {
        "added": added,
        "removed": removed,
        "modified": modified,
        "summary": {"added": len(added), "removed": len(removed), "modified": len(modified)},
    }


_EVENT_LOCATOR_TAGS = {"PAGE", "DATA"}
_SOURCE_LOCATOR_TAGS = {"_SRC", "PUBL", "NOTE", "PAGE", "DATA", "REFN"}
_EVENT_EVIDENCE_CAP = 50


def _citation_has_locator(document: GedcomDocument, citation: GedcomLine) -> bool:
    """True when a SOUR citation carries a locator, inline or via its SOUR record."""

    if _SOURCE_TOKEN_RE.search(citation.value):
        return True
    for child in citation.children:
        if child.tag in _EVENT_LOCATOR_TAGS and child.value.strip():
            return True
        if child.tag == "NOTE" and _SOURCE_TOKEN_RE.search(child.value):
            return True
    # Dereference the @Sxxx@ pointer: a locator living on the level-0 SOUR
    # record (_SRC, PUBL, NOTE, PAGE, DATA, REFN or a SRC-... token) counts.
    target = document.records.get(citation.value.strip())
    if target is None or target.tag != "SOUR":
        return False
    if _SOURCE_TOKEN_RE.search(target.value):
        return True
    for line in target.walk():
        if line is target:
            continue
        if line.tag in _SOURCE_LOCATOR_TAGS and line.value.strip():
            return True
        if _SOURCE_TOKEN_RE.search(line.value):
            return True
    return False


def event_evidence(document: GedcomDocument) -> dict[str, Any]:
    """Classify every INDI/FAM event by citation coverage.

    Statuses: ``exempt`` (empty marker with no DATE/PLAC/value, or ``DEAT N``),
    ``sourced`` (at least one SOUR citation carries a locator, inline or on the
    dereferenced ``@Sxxx@`` SOUR record), ``needs_locator`` (citations exist but
    none provides a locator), and ``unsourced`` (no SOUR citation at all).
    """

    counts = {"sourced": 0, "needs_locator": 0, "unsourced": 0, "exempt": 0, "total": 0}
    unsourced: list[dict[str, Any]] = []
    needs_locator: list[dict[str, Any]] = []
    for xref, record in document.records.items():
        if record.tag not in {"INDI", "FAM"}:
            continue
        for event in record.children:
            if event.tag not in _EVENT_TAGS:
                continue
            counts["total"] += 1
            has_date = any(child.tag == "DATE" and child.value.strip() for child in event.children)
            has_plac = any(child.tag == "PLAC" and child.value.strip() for child in event.children)
            if (not has_date and not has_plac and not event.value.strip()) or (
                event.tag == "DEAT" and event.value.strip().upper() == "N"
            ):
                counts["exempt"] += 1
                continue
            citations = event.children_named("SOUR")
            if not citations:
                counts["unsourced"] += 1
                if len(unsourced) < _EVENT_EVIDENCE_CAP:
                    unsourced.append({"xref": xref, "tag": event.tag, "line": event.number})
                continue
            if any(_citation_has_locator(document, citation) for citation in citations):
                counts["sourced"] += 1
                continue
            counts["needs_locator"] += 1
            if len(needs_locator) < _EVENT_EVIDENCE_CAP:
                needs_locator.append(
                    {
                        "xref": xref,
                        "tag": event.tag,
                        "line": event.number,
                        "sour": citations[0].value,
                    }
                )
    rated = counts["sourced"] + counts["needs_locator"] + counts["unsourced"]
    return {
        "counts": counts,
        "coverage_ratio": (counts["sourced"] / rated) if rated else None,
        "unsourced": unsourced,
        "needs_locator": needs_locator,
    }


def gedcom_audit(source: str | bytes | Path | GedcomDocument, **options: Any) -> GedcomReport:
    """Run structural and biological checks and return one report."""

    document = source if isinstance(source, GedcomDocument) else parse_gedcom(source)
    thresholds = options.pop("thresholds", {}) or {}
    thresholds.update(options)
    return document.audit(thresholds)


# Descriptive aliases used by callers that prefer explicit names.
check_gedcom = gedcom_check


def audit_gedcom(
    source: str | bytes | Path | GedcomDocument,
    thresholds: Mapping[str, Any] | None = None,
    **options: Any,
) -> GedcomReport:
    document = source if isinstance(source, GedcomDocument) else parse_gedcom(source)
    return document.audit(thresholds, **options)


__all__ = [
    "GedcomDocument",
    "GedcomIssue",
    "GedcomLine",
    "GedcomModel",
    "GedcomReport",
    "audit_gedcom",
    "biological_audit",
    "check_gedcom",
    "chronology_warnings",
    "event_evidence",
    "gedcom_audit",
    "gedcom_check",
    "legacy_compliance_warnings",
    "lint_stale",
    "parse_gedcom",
    "possibly_living",
    "query",
    "query_document",
    "query_gedcom",
    "read_gedcom",
    "redact_gedcom",
    "semantic_diff",
    "stats",
]
