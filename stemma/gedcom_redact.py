"""Privacy-preserving GEDCOM redaction: mask living people before export.

Pure stdlib plus the internal :mod:`stemma.dates` and :mod:`stemma.gedcom_model`
modules.  The redaction strategy — skeleton records for living individuals,
strict interval-based death confirmation, and fixed-point family propagation
of latest birth years — is adapted from ideas in the ethical-genealogy-agent-kit
project (MIT License, commit d4785f2).

Privacy rules implemented here:

- Death is confirmed ONLY by a ``DEAT``/``BURI``/``CREM`` event whose ``DATE``
  upper bound is known and not after today (strict ``[min_date, max_date]``
  interval semantics).  ``BEF YYYY`` means before 1 JAN of YYYY, so its upper
  bound is 31 DEC of YYYY-1 ( :func:`stemma.dates.date_bounds` keeps the whole
  of YYYY; this module tightens it locally without modifying ``dates.py``).
  Bare ``DEAT Y``, ``AFT`` dates, recent ``ABT`` dates and future dates never
  confirm death.
- Otherwise a person is deceased only when their latest possible birth year
  (own ``BIRT``/``CHR``/``BAPM`` upper bounds, tightened by fixed-point
  propagation through ``FAM`` links with ``min_parent_age``/``min_marriage_age``)
  is at most ``today.year - living_cutoff_years``.  Propagation runs at most
  ``len(individuals) + 2`` iterations so corrupt cycles always terminate.
- Living individuals are reduced to a skeleton (``NAME Living`` plus their
  ``FAMC``/``FAMS`` links); families with a living spouse lose all events;
  ``ASSO`` pointers to living people, notes and source titles mentioning
  living names, and media files mentioning living names are removed or
  neutralized; submitter records and header contact fields are stripped.
- The exported text is strict GEDCOM 5.5.1 (UTF-8, LF endings, no BOM, valid
  ``HEAD``/``TRLR``) with every xref renumbered, and it is re-parsed and
  audited before being returned; any failure raises :class:`ValueError`.

The post-export self-audit deliberately EXCLUDES ``NAME`` subtrees of
deceased individuals from the living-name scan, so a living grandchild
``Jean Dupont`` (1998) never blocks exporting his deceased great-grandfather
``Jean Dupont`` (1895-1972).

Note: :mod:`stemma.gedcom_model` re-exports :func:`redact_gedcom`, so this
module imports ``gedcom_model`` lazily (inside functions) to avoid a circular
import at module load time.
"""

from __future__ import annotations

import re
from collections import defaultdict, deque
from datetime import date, timedelta
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

from .dates import date_bounds, parse_gedcom_date

if TYPE_CHECKING:
    from . import gedcom_model

__all__ = ["classify_living_status", "redact_gedcom"]

_DEATH_TAGS = ("DEAT", "BURI", "CREM")
_BIRTH_TAGS = ("BIRT", "CHR", "BAPM")
_FAM_MEMBER_TAGS = ("HUSB", "WIFE", "CHIL")
_FAM_EVENT_TAGS = {"ANUL", "DIV", "DIVF", "ENGA", "EVEN", "FACT", "MARC", "MARB", "MARR", "MARL", "MARS"}
_SKELETON_INDI_TAGS = {"FAMC", "FAMS", "NAME"}
_SKELETON_FAM_TAGS = {"CHIL", "HUSB", "WIFE"}
_HEADER_PRIVATE_TAGS = {"ADDR", "EMAIL", "PHON", "SUBM"}
_POINTER_EXPECTS = {
    "ASSO": "INDI",
    "CHIL": "INDI",
    "FAMC": "FAM",
    "FAMS": "FAM",
    "HUSB": "INDI",
    "NOTE": "NOTE",
    "OBJE": "OBJE",
    "REPO": "REPO",
    "SOUR": "SOUR",
    "SUBM": "SUBM",
    "WIFE": "INDI",
}
_POINTER_RE = re.compile(r"^@[^@\s]+@$")
_XREF_PREFIX = {"FAM": "F", "INDI": "I", "NOTE": "N", "OBJE": "O", "REPO": "R", "SOUR": "S", "SUBM": "U"}
_LIVING_NAME_VALUE = "Living"
_DIRECTIONS = (None, "ancestors", "descendants", "both")
_SLICE_PURGED_TAGS = ("NOTE", "OBJE", "REPO", "SOUR")


def _gm() -> ModuleType:
    """Return :mod:`stemma.gedcom_model`, imported lazily to avoid a load-time cycle."""
    from . import gedcom_model

    return gedcom_model


def _norm(text: str) -> str:
    """Normalize free text for name matching (case, separators, whitespace)."""
    folded = text.casefold()
    folded = re.sub(r"[/\_-]+", " ", folded)
    return re.sub(r"\s+", " ", folded).strip()


def _split_name(value: str) -> tuple[str, str, str]:
    """Split a GEDCOM ``NAME`` value into ``(given, surname, full)``."""
    text = value.strip()
    if not text:
        return "", "", ""
    if "/" in text:
        before, _, rest = text.partition("/")
        surname = rest.split("/")[0] if "/" in rest else rest
        given = before.strip()
        surname = surname.strip()
        return given, surname, f"{given} {surname}".strip()
    parts = text.split()
    return parts[0], " ".join(parts[1:]), text


def _name_pattern(normalized: str) -> re.Pattern[str]:
    return re.compile(r"\b" + re.escape(normalized) + r"\b")


def _patterns(names: set[str]) -> list[re.Pattern[str]]:
    return [_name_pattern(name) for name in sorted(names) if name]


def _basename(value: str) -> str:
    parts = re.split(r"[/\\]", value.strip())
    return parts[-1] if parts else value.strip()


def _is_absolute_path(value: str) -> bool:
    text = value.strip()
    return text.startswith(("/", "\\", "~", "file://")) or re.match(r"^[A-Za-z]:[/\\]", text) is not None


def _all_text(line: gedcom_model.GedcomLine) -> str:
    """Concatenate a line value with all descendant values (CONT/CONC text)."""
    parts = [line.value]
    for desc in line.walk():
        if desc is not line:
            parts.append(desc.value)
    return " ".join(part for part in parts if part)


def _date_interval(value: str) -> tuple[date | None, date | None]:
    """Return the strict ``[min_date, max_date]`` interval of a GEDCOM date.

    ``BEF X`` means strictly before the start of X, so a bare ``BEF YYYY``
    has upper bound ``date(YYYY - 1, 12, 31)``.
    """
    parsed = parse_gedcom_date(value)
    if parsed.precision == "unknown":
        return None, None
    if parsed.precision == "before" and parsed.end is not None:
        year, month, day = parsed.end
        try:
            return None, date(year, month or 1, day or 1) - timedelta(days=1)
        except OverflowError:
            return None, None
    return date_bounds(parsed)


def _confirmed_deceased_strict(person: gedcom_model.GedcomLine, reference: date) -> bool:
    """True only when a death-event ``DATE`` upper bound is known and ``<= reference``."""
    for tag in _DEATH_TAGS:
        for event in person.children_named(tag):
            date_line = event.child("DATE")
            if date_line is None:
                continue
            _, max_d = _date_interval(date_line.value)
            if max_d is not None and max_d <= reference:
                return True
    return False


def _check_thresholds(living_cutoff_years: int, min_parent_age: int, min_marriage_age: int) -> None:
    if living_cutoff_years <= 0:
        raise ValueError("living_cutoff_years must be positive")
    if min_parent_age < 0 or min_marriage_age < 0:
        raise ValueError("min_parent_age and min_marriage_age must be >= 0")


def classify_living_status(
    document: gedcom_model.GedcomDocument | str | bytes | Path,
    *,
    living_cutoff_years: int = 110,
    min_parent_age: int = 12,
    min_marriage_age: int = 12,
    today: date | None = None,
) -> tuple[set[str], set[str]]:
    """Classify every INDI as living or deceased; return ``(living_xrefs, deceased_xrefs)``.

    Xrefs keep their ``@...@`` form.  A person is deceased when a strict
    death-date interval ended on or before ``today``, OR when the fixed-point
    latest birth year is at most ``today.year - living_cutoff_years``.
    Everyone else is treated as living (privacy-conservative).  This helper
    centralizes the thresholds so callers (e.g. ``stemma.living``) never
    duplicate them.
    """
    gm = _gm()
    doc = document if isinstance(document, gm.GedcomDocument) else gm.parse_gedcom(document)
    reference = today if today is not None else date.today()
    _check_thresholds(living_cutoff_years, min_parent_age, min_marriage_age)
    individuals = {xref: rec for xref, rec in doc.records.items() if rec.tag == "INDI"}
    families = [rec for rec in doc.records.values() if rec.tag == "FAM"]

    confirmed = {xref for xref, person in individuals.items() if _confirmed_deceased_strict(person, reference)}

    latest_birth: dict[str, int] = {}
    for xref, person in individuals.items():
        years: list[int] = []
        for tag in _BIRTH_TAGS:
            for event in person.children_named(tag):
                for date_line in event.children_named("DATE"):
                    _, max_d = _date_interval(date_line.value)
                    if max_d is not None:
                        years.append(max_d.year)
        if years:
            # Latest possible birth year: death is confirmed only when even
            # the latest bound exceeds the cutoff (privacy-conservative).
            latest_birth[xref] = max(years)

    # Fixed-point propagation, bounded so corrupt cycles always terminate.
    for _ in range(len(individuals) + 2):
        changed = False
        for fam in families:
            parents = [link.value.strip() for tag in ("HUSB", "WIFE") for link in fam.children_named(tag)]
            children = [link.value.strip() for link in fam.children_named("CHIL")]
            for child in children:
                if child not in latest_birth:
                    continue
                bound = latest_birth[child] - min_parent_age
                for parent in parents:
                    if parent not in individuals:
                        continue
                    current = latest_birth.get(parent)
                    if current is None or bound < current:
                        latest_birth[parent] = bound
                        changed = True
            for marr in fam.children_named("MARR"):
                for date_line in marr.children_named("DATE"):
                    _, max_d = _date_interval(date_line.value)
                    if max_d is None:
                        continue
                    bound = max_d.year - min_marriage_age
                    for spouse in parents:
                        if spouse not in individuals:
                            continue
                        current = latest_birth.get(spouse)
                        if current is None or bound < current:
                            latest_birth[spouse] = bound
                            changed = True
        if not changed:
            break

    cutoff_year = reference.year - living_cutoff_years
    living: set[str] = set()
    deceased: set[str] = set()
    for xref in individuals:
        if xref in confirmed or (xref in latest_birth and latest_birth[xref] <= cutoff_year):
            deceased.add(xref)
        else:
            living.add(xref)
    return living, deceased


def _normalize_xref(value: str) -> str:
    text = str(value).strip()
    if len(text) > 2 and text.startswith("@") and text.endswith("@"):
        return text
    return f"@{text.strip('@')}@"


def _collect_name_evidence(
    doc: gedcom_model.GedcomDocument, living: set[str]
) -> tuple[list[re.Pattern[str]], dict[str, set[str]], list[re.Pattern[str]]]:
    """Collect living full-name patterns, per-family living given names, and all living given names."""
    full_names: set[str] = set()
    given_of: dict[str, set[str]] = defaultdict(set)
    for xref in living:
        person = doc.records.get(xref)
        if person is None or person.tag != "INDI":
            continue
        for name_line in person.children_named("NAME"):
            given, _, full = _split_name(name_line.value)
            if full.strip():
                full_names.add(_norm(full))
            if given.strip():
                given_of[xref].add(_norm(given))
    given_by_family: dict[str, set[str]] = defaultdict(set)
    all_given: set[str] = set()
    for names in given_of.values():
        all_given.update(names)
    for xref, rec in doc.records.items():
        if rec.tag != "FAM":
            continue
        for tag in _FAM_MEMBER_TAGS:
            for link in rec.children_named(tag):
                member = link.value.strip()
                if member in given_of:
                    given_by_family[xref].update(given_of[member])
    return _patterns(full_names), given_by_family, _patterns(all_given)


def _collect_living_obje_refs(doc: gedcom_model.GedcomDocument, living: set[str]) -> set[str]:
    """Top-level OBJE xrefs referenced by living individuals (media attached to living people)."""
    refs: set[str] = set()
    for xref in living:
        person = doc.records.get(xref)
        if person is None or person.tag != "INDI":
            continue
        for line in person.children_named("OBJE"):
            value = line.value.strip()
            if _POINTER_RE.fullmatch(value):
                refs.add(value)
    return refs


def _subtree_keep(
    records: dict[str, gedcom_model.GedcomLine],
    root_xref: str,
    direction: str | None,
    max_generations: int | None,
) -> set[str]:
    """Cycle-safe BFS keeping the root plus ancestors and/or descendants."""
    root = _normalize_xref(root_xref)
    record = records.get(root)
    if record is None or record.tag != "INDI":
        raise ValueError(f"root_xref {root_xref!r} does not reference an INDI record")

    def walk(step: Any) -> set[str]:
        seen = {root}
        queue = deque([(root, 0)])
        while queue:
            xref, depth = queue.popleft()
            if max_generations is not None and depth >= max_generations:
                continue
            person = records.get(xref)
            if person is None or person.tag != "INDI":
                continue
            for nxt in step(person):
                if nxt not in seen and nxt in records:
                    seen.add(nxt)
                    queue.append((nxt, depth + 1))
        return seen

    def ancestors(person: gedcom_model.GedcomLine) -> Any:
        for famc in person.children_named("FAMC"):
            fam = records.get(famc.value.strip())
            if fam is None or fam.tag != "FAM":
                continue
            for tag in ("HUSB", "WIFE"):
                for link in fam.children_named(tag):
                    yield link.value.strip()

    def descendants(person: gedcom_model.GedcomLine) -> Any:
        for fams in person.children_named("FAMS"):
            fam = records.get(fams.value.strip())
            if fam is None or fam.tag != "FAM":
                continue
            for link in fam.children_named("CHIL"):
                yield link.value.strip()

    keep = {root}
    if direction in ("ancestors", "both"):
        keep |= walk(ancestors)
    if direction in ("descendants", "both"):
        keep |= walk(descendants)
    return keep


class _Redactor:
    """Mutable redaction pipeline over a cloned GEDCOM tree (pre-renumbering xrefs)."""

    def __init__(
        self,
        doc: gedcom_model.GedcomDocument,
        living: set[str],
        deceased: set[str],
        *,
        root_xref: str | None,
        direction: str | None,
        max_generations: int | None,
    ) -> None:
        self.gm = _gm()
        self.roots = [self._clone(root, None) for root in doc.roots]
        self.records: dict[str, gedcom_model.GedcomLine] = {}
        self._reindex()
        self.living = living
        self.deceased = deceased
        self.counts = {
            "living_redacted_count": 0,
            "deceased_count": 0,
            "notes_removed_count": 0,
            "media_redacted_count": 0,
            "fam_events_removed_count": 0,
            "asso_removed_count": 0,
            "orphans_purged_count": 0,
        }
        self.media_counter = 0
        self.mapping: dict[str, str] = {}
        # Name evidence comes from the FULL document (before slicing) so notes
        # mentioning even sliced-away living people are still scrubbed.
        self.full_patterns, self.given_by_family, self.all_given_patterns = _collect_name_evidence(doc, living)
        self.obje_refs_from_living = _collect_living_obje_refs(doc, living)
        self._given_pattern_cache: dict[tuple[str, str | None], list[re.Pattern[str]]] = {}
        self.slice_requested = root_xref is not None
        if root_xref is not None:
            keep = _subtree_keep(self.records, root_xref, direction, max_generations)
            self._apply_slice(keep)

    # ------------------------------------------------------------------ tree helpers

    def _clone(self, line: gedcom_model.GedcomLine, parent: Any) -> gedcom_model.GedcomLine:
        clone = self.gm.GedcomLine(line.level, line.tag, line.value, line.xref, line.raw, line.number)
        clone.parent = parent
        clone.children = [self._clone(child, clone) for child in line.children]
        return clone

    def _reindex(self) -> None:
        self.records = {root.xref: root for root in self.roots if root.xref}

    def _remove_line(self, line: gedcom_model.GedcomLine) -> None:
        parent = line.parent
        if parent is None:
            self.roots = [root for root in self.roots if root is not line]
        else:
            parent.children = [child for child in parent.children if child is not line]

    @staticmethod
    def _owner(line: gedcom_model.GedcomLine) -> gedcom_model.GedcomLine:
        node = line
        while node.parent is not None:
            node = node.parent
        return node

    # ------------------------------------------------------------------ subtree slicing

    def _apply_slice(self, keep: set[str]) -> None:
        orphans = 0
        self.roots = [root for root in self.roots if not (root.xref and root.tag == "INDI" and root.xref not in keep)]
        orphans += sum(1 for xref in list(self.records) if xref not in keep and self.records[xref].tag == "INDI")
        self._reindex()
        dropped_fams: set[str] = set()
        for xref, fam in list(self.records.items()):
            if fam.tag != "FAM":
                continue
            members = 0
            new_children = []
            for child in fam.children:
                if child.tag in _FAM_MEMBER_TAGS:
                    if child.value.strip() not in keep:
                        orphans += 1
                        continue
                    members += 1
                new_children.append(child)
            if members < 2:
                # A family that no longer connects two kept individuals is dropped.
                dropped_fams.add(xref)
                orphans += 1
                continue
            fam.children = new_children
        if dropped_fams:
            self.roots = [root for root in self.roots if root.xref not in dropped_fams]
            self._reindex()
            for root in self.roots:
                for line in list(root.walk()):
                    if line.tag in ("FAMC", "FAMS") and line.value.strip() in dropped_fams:
                        self._remove_line(line)
                        orphans += 1
        self.counts["orphans_purged_count"] += orphans

    # ------------------------------------------------------------------ redaction sweeps

    def _skeletonize_living_indi(self) -> None:
        for xref in sorted(self.living):
            person = self.records.get(xref)
            if person is None or person.tag != "INDI":
                continue
            new_children = []
            has_name = False
            for child in person.children:
                if child.tag == "NAME":
                    if not has_name:
                        placeholder = self.gm.GedcomLine(1, "NAME", _LIVING_NAME_VALUE)
                        placeholder.parent = person
                        new_children.append(placeholder)
                        has_name = True
                    continue
                if child.tag in ("FAMC", "FAMS"):
                    new_children.append(child)
                    continue
                if child.tag == "NOTE":
                    self.counts["notes_removed_count"] += 1
                elif child.tag == "OBJE":
                    self.counts["media_redacted_count"] += 1
                elif child.tag == "ASSO":
                    self.counts["asso_removed_count"] += 1
                # Everything else (dates, places, OCCU, events, SOUR, SEX...)
                # is dropped: a living person exports as a bare skeleton.
            if not has_name:
                placeholder = self.gm.GedcomLine(1, "NAME", _LIVING_NAME_VALUE)
                placeholder.parent = person
                new_children.insert(0, placeholder)
            person.children = new_children
            self.counts["living_redacted_count"] += 1

    def _fam_has_living_spouse(self, fam: gedcom_model.GedcomLine) -> bool:
        return any(child.value.strip() in self.living for child in fam.children if child.tag in ("HUSB", "WIFE"))

    def _skeletonize_living_families(self) -> None:
        for fam in list(self.records.values()):
            if fam.tag != "FAM" or not self._fam_has_living_spouse(fam):
                continue
            new_children = []
            for child in fam.children:
                if child.tag in _SKELETON_FAM_TAGS:
                    new_children.append(child)
                    continue
                if child.tag in _FAM_EVENT_TAGS:
                    self.counts["fam_events_removed_count"] += 1
                elif child.tag == "NOTE":
                    self.counts["notes_removed_count"] += 1
                elif child.tag == "OBJE":
                    self.counts["media_redacted_count"] += 1
                elif child.tag == "ASSO":
                    self.counts["asso_removed_count"] += 1
            fam.children = new_children

    def _sweep_asso(self) -> None:
        doomed = [
            line
            for root in self.roots
            for line in root.walk()
            if line.tag == "ASSO" and line.value.strip() in self.living
        ]
        for line in doomed:
            self._remove_line(line)
            self.counts["asso_removed_count"] += 1

    def _media_placeholder(self, original: str) -> str:
        base = _basename(original)
        ext = ""
        if "." in base and not base.startswith("."):
            ext = base[base.rindex(".") :]
        if ext == ".":
            ext = ""
        return f"redacted_media_{self.media_counter}{ext}"

    def _sweep_obje(self) -> None:
        for root in self.roots:
            for line in list(root.walk()):
                if line.tag != "OBJE" or _POINTER_RE.fullmatch(line.value.strip()):
                    continue  # pointer lines are handled via their target record
                owner = self._owner(line)
                file_line = line.child("FILE")
                titl_line = line.child("TITL")
                hard = line is owner and owner.tag == "OBJE" and owner.xref in self.obje_refs_from_living
                text = _norm(
                    " ".join(
                        value
                        for value in (file_line.value if file_line else "", titl_line.value if titl_line else "")
                        if value
                    )
                )
                mentioned = any(pattern.search(text) for pattern in self.full_patterns)
                if hard or mentioned:
                    if file_line is not None:
                        self.media_counter += 1
                        file_line.value = self._media_placeholder(file_line.value)
                    if titl_line is not None:
                        self._remove_line(titl_line)
                    self.counts["media_redacted_count"] += 1
                elif file_line is not None:
                    basename = _basename(file_line.value)
                    if basename != file_line.value:
                        file_line.value = basename

    def _owner_given_patterns(self, owner: gedcom_model.GedcomLine) -> list[re.Pattern[str]]:
        key = (owner.tag, owner.xref)
        cached = self._given_pattern_cache.get(key)
        if cached is not None:
            return cached
        patterns = list(self.full_patterns)
        if owner.tag == "INDI":
            names: set[str] = set()
            for tag in ("FAMC", "FAMS"):
                for link in owner.children_named(tag):
                    names.update(self.given_by_family.get(link.value.strip(), ()))
            patterns.extend(_patterns(names))
        elif owner.tag == "FAM":
            patterns.extend(_patterns(self.given_by_family.get(owner.xref, set())))
        else:
            # Top-level NOTE/SOUR/REPO records and the header have no family
            # cluster; match against every living given name (conservative).
            patterns.extend(self.all_given_patterns)
        self._given_pattern_cache[key] = patterns
        return patterns

    def _matches(self, text: str, patterns: list[re.Pattern[str]]) -> bool:
        return any(pattern.search(text) for pattern in patterns)

    def _sweep_notes(self) -> None:
        doomed = []
        for root in list(self.roots):
            if root.tag == "NOTE":
                if self._matches(_norm(_all_text(root)), self._owner_given_patterns(root)):
                    doomed.append(root)
                continue
            for line in list(root.walk()):
                if line is root or line.tag != "NOTE" or _POINTER_RE.fullmatch(line.value.strip()):
                    continue
                owner = self._owner(line)
                if owner.tag == "INDI" and owner.xref in self.living:
                    continue  # already dropped by the individual skeleton
                if owner.tag == "FAM" and self._fam_has_living_spouse(owner):
                    continue  # already dropped by the family skeleton
                if self._matches(_norm(_all_text(line)), self._owner_given_patterns(owner)):
                    doomed.append(line)
        for line in doomed:
            self._remove_line(line)
            self.counts["notes_removed_count"] += 1

    def _sweep_source_titles(self) -> None:
        doomed = []
        for root in self.roots:
            for line in list(root.walk()):
                if line.tag != "TITL" or line.parent is None or line.parent.tag != "SOUR":
                    continue
                owner = self._owner(line)
                if self._matches(_norm(_all_text(line)), self._owner_given_patterns(owner)):
                    doomed.append(line)
        for line in doomed:
            self._remove_line(line)
            self.counts["notes_removed_count"] += 1

    # ------------------------------------------------------------------ header, purge, renumber

    def _clean_header_and_subm(self) -> None:
        gm = self.gm
        self.roots = [root for root in self.roots if root.tag != "SUBM"]
        head = next((root for root in self.roots if root.tag == "HEAD"), None)
        if head is None:
            head = gm.GedcomLine(0, "HEAD")
            self.roots.insert(0, head)
        seen_head = False
        kept_roots = []
        for root in self.roots:
            if root.tag == "HEAD":
                if seen_head:
                    continue
                seen_head = True
            kept_roots.append(root)
        self.roots = kept_roots
        head.children = [
            child
            for child in head.children
            if child.tag not in _HEADER_PRIVATE_TAGS and not (child.tag == "FILE" and _is_absolute_path(child.value))
        ]
        gedc = head.child("GEDC")
        if gedc is None:
            gedc = gm.GedcomLine(1, "GEDC")
            gedc.parent = head
            head.children.append(gedc)
        vers = gedc.child("VERS")
        if vers is None:
            vers = gm.GedcomLine(2, "VERS", "5.5.1")
            vers.parent = gedc
            gedc.children.append(vers)
        elif vers.value.strip() != "5.5.1":
            vers.value = "5.5.1"
        char = head.child("CHAR")
        if char is None:
            char = gm.GedcomLine(1, "CHAR", "UTF-8")
            char.parent = head
            head.children.append(char)
        elif char.value.strip().upper() != "UTF-8":
            char.value = "UTF-8"
        self.roots = [root for root in self.roots if root is not head]
        self.roots.insert(0, head)
        trlr = next((root for root in self.roots if root.tag == "TRLR"), None)
        if trlr is None:
            self.roots.append(gm.GedcomLine(0, "TRLR"))
        else:
            self.roots = [root for root in self.roots if root is not trlr]
            self.roots.append(trlr)

    def _purge_dangling_pointers(self) -> None:
        doomed = []
        for root in self.roots:
            for line in list(root.walk()):
                if line is root:
                    continue
                expected = _POINTER_EXPECTS.get(line.tag)
                if expected is None:
                    continue
                value = line.value.strip()
                if not _POINTER_RE.fullmatch(value):
                    continue
                target = self.records.get(value)
                if target is None or target.tag != expected:
                    doomed.append(line)
        for line in doomed:
            self._remove_line(line)
            self.counts["orphans_purged_count"] += 1

    def _purge_unreferenced_records(self) -> None:
        referenced = set()
        for root in self.roots:
            for line in root.walk():
                value = line.value.strip()
                if _POINTER_RE.fullmatch(value):
                    referenced.add(value)
        for root in list(self.roots):
            if root.xref and root.tag in _SLICE_PURGED_TAGS and root.xref not in referenced:
                self._remove_line(root)
                self.counts["orphans_purged_count"] += 1

    def _renumber(self) -> None:
        counters: dict[str, int] = defaultdict(int)
        used: set[str] = set()
        mapping: dict[str, str] = {}
        for root in self.roots:
            if not root.xref:
                continue
            prefix = _XREF_PREFIX.get(root.tag) or (root.tag[:1].upper() or "X")
            candidate = ""
            while not candidate or candidate in used:
                counters[prefix] += 1
                candidate = f"@{prefix}{counters[prefix]}@"
            used.add(candidate)
            mapping[root.xref] = candidate
        for root in self.roots:
            for line in root.walk():
                if line.xref in mapping:
                    line.xref = mapping[line.xref]
                if line.value in mapping:
                    line.value = mapping[line.value]
        self.mapping = mapping

    def _serialize(self) -> str:
        out: list[str] = []

        def emit(line: gedcom_model.GedcomLine, level: int) -> None:
            parts = [str(level)]
            if line.xref:
                parts.append(line.xref)
            parts.append(line.tag)
            if line.value:
                parts.append(line.value)
            out.append(" ".join(parts))
            for child in line.children:
                emit(child, level + 1)

        for root in self.roots:
            emit(root, 0)
        return "\n".join(out) + "\n"

    # ------------------------------------------------------------------ self-audit

    def _audit_scan(
        self,
        line: gedcom_model.GedcomLine,
        owner_xref: str | None,
        in_name: bool,
        excluded_name_owners: set[str],
        living_new: set[str],
    ) -> None:
        in_name = in_name or line.tag == "NAME"
        if in_name and owner_xref in excluded_name_owners:
            # Homonym-safe: NAME subtrees of deceased (and living) individuals
            # are excluded from the living-name scan.
            return
        value = line.value.strip()
        if line.tag == "ASSO" and value in living_new:
            raise ValueError(f"audit: ASSO still points to living individual {value}")
        if value and not _POINTER_RE.fullmatch(value):
            hay = _norm(_all_text(line))
            for pattern in self.full_patterns:
                if pattern.search(hay):
                    raise ValueError(f"audit: <{line.tag}> value leaks a living full name: {value!r}")
        for child in line.children:
            self._audit_scan(child, owner_xref, in_name, excluded_name_owners, living_new)

    def _audit(self, text: str) -> dict[str, Any]:
        doc = self.gm.parse_gedcom(text)
        check = doc.check()
        if not check.valid:
            errors = "; ".join(f"{error['code']}: {error['message']}" for error in check.errors[:5])
            raise ValueError(f"redact_gedcom produced an invalid GEDCOM ({errors})")
        living_new = {self.mapping[xref] for xref in self.living if xref in self.mapping}
        deceased_new = {self.mapping[xref] for xref in self.deceased if xref in self.mapping}
        records = doc.records
        # (1) Living individuals must be bare skeletons.
        for xref in sorted(living_new):
            record = records.get(xref)
            if record is None or record.tag != "INDI":
                raise ValueError(f"audit: living individual {xref} is missing from the export")
            for line in record.walk():
                if line is record:
                    continue
                if line.tag not in _SKELETON_INDI_TAGS:
                    raise ValueError(f"audit: living individual {xref} retains <{line.tag}> data")
                if line.tag == "NAME" and _norm(line.value) not in ("living", "private"):
                    raise ValueError(f"audit: living individual {xref} keeps a real NAME {line.value!r}")
        # (2) Families with a living spouse must not retain family events.
        for xref, record in records.items():
            if record.tag != "FAM":
                continue
            spouses = [child.value.strip() for child in record.children if child.tag in ("HUSB", "WIFE")]
            if not any(spouse in living_new for spouse in spouses):
                continue
            for line in record.walk():
                if line is not record and line.tag not in _SKELETON_FAM_TAGS:
                    raise ValueError(f"audit: family {xref} with a living spouse retains <{line.tag}>")
        # (3) No surviving free text may mention a living full name, and no
        # ASSO may point at a living individual.
        excluded_name_owners = living_new | deceased_new
        for root in doc.roots:
            self._audit_scan(root, root.xref, False, excluded_name_owners, living_new)
        report = dict(self.counts)
        report["valid"] = True
        return report

    # ------------------------------------------------------------------ pipeline

    def run(self) -> tuple[str, dict[str, Any]]:
        self.counts["deceased_count"] = sum(
            1 for xref in self.deceased if xref in self.records and self.records[xref].tag == "INDI"
        )
        self._skeletonize_living_indi()
        self._skeletonize_living_families()
        self._sweep_asso()
        self._sweep_obje()
        self._sweep_notes()
        self._sweep_source_titles()
        self._clean_header_and_subm()
        self._reindex()
        self._purge_dangling_pointers()
        if self.slice_requested:
            self._purge_unreferenced_records()
            self._reindex()
        self._renumber()
        text = self._serialize()
        report = self._audit(text)
        return text, report


def redact_gedcom(
    document: gedcom_model.GedcomDocument | str | bytes | Path,
    *,
    living_cutoff_years: int = 110,
    min_parent_age: int = 12,
    min_marriage_age: int = 12,
    today: date | None = None,
    root_xref: str | None = None,
    direction: str | None = None,
    max_generations: int | None = None,
) -> tuple[str, dict[str, Any]]:
    """Redact living people from a GEDCOM document; return ``(redacted_text, report)``.

    ``document`` accepts a parsed :class:`~stemma.gedcom_model.GedcomDocument`
    or any ``str``/``bytes``/``Path`` source accepted by
    :func:`~stemma.gedcom_model.parse_gedcom`.  ``today`` defaults to
    ``date.today()``.

    Subtree slicing: when ``root_xref`` is given, only that individual plus
    the relatives selected by ``direction`` (``"ancestors"``, ``"descendants"``,
    ``"both"``, or ``None`` for the root alone) within ``max_generations``
    generations are kept, together with the families connecting them;
    orphaned pointers and unreferenced ``SOUR``/``NOTE``/``REPO``/``OBJE``
    records are purged (counted in ``orphans_purged_count``).  Without
    ``root_xref`` the whole document is exported.

    The report carries ``living_redacted_count``, ``deceased_count``,
    ``notes_removed_count``, ``media_redacted_count``,
    ``fam_events_removed_count``, ``asso_removed_count``,
    ``orphans_purged_count`` and ``valid``.  The generated text is re-parsed
    and audited; structural invalidity or any detected privacy leak raises
    :class:`ValueError`.  Input must be structurally reciprocal (FAM/INDI
    links pointing at each other); one-sided links make the audit raise.
    """
    if direction not in _DIRECTIONS:
        raise ValueError(f"direction must be one of {_DIRECTIONS}, got {direction!r}")
    if max_generations is not None and max_generations < 0:
        raise ValueError("max_generations must be >= 0 or None")
    gm = _gm()
    doc = document if isinstance(document, gm.GedcomDocument) else gm.parse_gedcom(document)
    reference = today if today is not None else date.today()
    living, deceased = classify_living_status(
        doc,
        living_cutoff_years=living_cutoff_years,
        min_parent_age=min_parent_age,
        min_marriage_age=min_marriage_age,
        today=reference,
    )
    redactor = _Redactor(
        doc,
        living,
        deceased,
        root_xref=root_xref,
        direction=direction,
        max_generations=max_generations,
    )
    return redactor.run()
