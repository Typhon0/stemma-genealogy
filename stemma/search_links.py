"""Pre-filled human search links to accompany HITL pauses.

Pure stdlib, zero network.  Adapted from ideas in the
ethical-genealogy-agent-kit project (MIT License, commit d4785f2).
Every link is an ordinary public search page for a HUMAN to open in a
browser; nothing here automates access to a portal or bypasses a wall.

Honesty rules:

- ``in_link`` lists ONLY the input fields actually encoded in ``url``.
- ``link_status`` is ``"manual"`` for every template: none of these URLs
  has been verified against the live site from this offline module, so a
  human must confirm them before relying on one.  A later commit may
  upgrade a template to ``"tested"`` after manual verification.
- ``policy_status`` comes from the curated host policy and is informative.
"""

from __future__ import annotations

from typing import Any, Sequence
from urllib.parse import urlencode

from .archive_policy import classify_host

_FIELD_ORDER = ("surname", "given", "year_from", "year_to", "place")

# Site templates.  ``kind`` is "fields" (one URL param per input field),
# "text" (a single URL param carrying the full query text), or "manual"
# (no params encoded; the human uses the on-site search form).
_SITES: dict[str, dict[str, Any]] = {
    "familysearch": {
        "name": "FamilySearch",
        "base_url": "https://www.familysearch.org/search/record/results",
        "kind": "fields",
        "params": (
            ("q.surname", "surname"),
            ("q.givenName", "given"),
            ("q.birthLikeDate.from", "year_from"),
            ("q.birthLikeDate.to", "year_to"),
            ("q.birthLikePlace", "place"),
        ),
        "steps": "Open in a browser, sign in if prompted, and review matches manually; automated access is locked.",
    },
    "geneanet": {
        "name": "Geneanet",
        "base_url": "https://www.geneanet.org/recherche/",
        "kind": "fields",
        "params": (("nom", "surname"), ("prenom", "given")),
        "steps": "Open in a browser and complete the search form manually (add dates/place in the form).",
    },
    "filae": {
        "name": "Filae",
        "base_url": "https://www.filae.com/recherche/",
        "kind": "manual",
        "steps": "Open the Filae search page in a browser (subscription may be required).",
    },
    "gallica": {
        "name": "Gallica (BnF)",
        "base_url": "https://gallica.bnf.fr/SRU",
        "kind": "text",
        "param": "query",
        "prefix": (("operation", "searchRetrieve"), ("version", "1.2")),
        "wrap": 'gallica all "{text}"',
        "steps": "Open the SRU URL in a browser or a SRU client and review the returned notices manually.",
    },
    "open_archives": {
        "name": "Open Archieven",
        "base_url": "https://www.openarchieven.nl/search",
        "kind": "text",
        "param": "name",
        "steps": "Open in a browser and refine the search manually (dates, place, archive).",
    },
    "delpher": {
        "name": "Delpher (KB)",
        "base_url": "https://www.delpher.nl/nl/results",
        "kind": "text",
        "param": "query",
        "steps": "Open in a browser and refine the search manually (newspaper, date range).",
    },
    "belgicapress": {
        "name": "BelgicaPress (KBR)",
        "base_url": "https://www.belgicapress.be/",
        "kind": "manual",
        "steps": "Open the BelgicaPress search page in a browser.",
    },
    "antenati": {
        "name": "Portale Antenati",
        "base_url": "https://antenati.cultura.gov.it/",
        "kind": "manual",
        "steps": "Open the Antenati portal in a browser and use the 'Research' search form.",
    },
    "matricula": {
        "name": "Matricula Online",
        "base_url": "https://data.matricula-online.eu/",
        "kind": "manual",
        "steps": "Open Matricula in a browser and browse the register by place and year.",
    },
    "archion": {
        "name": "Archion",
        "base_url": "https://www.archion.de/",
        "kind": "manual",
        "steps": "Open Archion in a browser, sign in if needed, and use the register search.",
    },
    "findagrave": {
        "name": "Find a Grave",
        "base_url": "https://www.findagrave.com/memorial/search",
        "kind": "fields",
        "params": (("lastname", "surname"), ("firstname", "given"), ("location", "place")),
        "steps": "Open in a browser and review the memorial matches manually.",
    },
}


def _field_values(
    surname: str,
    given: str,
    year_from: int | None,
    year_to: int | None,
    place: str,
) -> dict[str, str]:
    return {
        "surname": surname.strip(),
        "given": given.strip(),
        "year_from": str(year_from) if year_from is not None else "",
        "year_to": str(year_to) if year_to is not None else "",
        "place": place.strip(),
    }


def _query_text(fields: dict[str, str]) -> str:
    """Human-readable rendering of the search fields."""

    name = " ".join(part for part in (fields["given"], fields["surname"]) if part)
    parts = [name] if name else []
    if fields["year_from"] or fields["year_to"]:
        parts.append(f"{fields['year_from'] or '...'}-{fields['year_to'] or '...'}")
    if fields["place"]:
        parts.append(fields["place"])
    return ", ".join(parts)


def _build_url(spec: dict[str, Any], fields: dict[str, str], query_text: str) -> tuple[str, list[str]]:
    """Build the URL and the list of fields actually encoded in it."""

    kind = spec["kind"]
    params: list[tuple[str, str]] = list(spec.get("prefix", ()))
    in_link: list[str] = []
    if kind == "fields":
        for url_name, field in spec["params"]:
            value = fields[field]
            if value:
                params.append((url_name, value))
                in_link.append(field)
    elif kind == "text" and query_text:
        text = spec.get("wrap", "{text}").format(text=query_text)
        params.append((spec["param"], text))
        in_link = [field for field in _FIELD_ORDER if fields[field]]
    url = spec["base_url"]
    if params:
        separator = "&" if "?" in url else "?"
        url = f"{url}{separator}{urlencode(params)}"
    return url, in_link


def build_search_links(
    surname: str,
    *,
    given: str = "",
    year_from: int | None = None,
    year_to: int | None = None,
    place: str = "",
    sites: Sequence[str] | None = None,
    disabled_sites: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Build pre-filled human search URLs for the given person fields.

    ``sites`` restricts the output to the named site keys; ``disabled_sites``
    excludes keys.  Unknown keys raise ``ValueError``.  Each item carries
    ``site``, ``name``, ``url``, ``query_text``, ``in_link`` (fields actually
    encoded in the URL), ``manual_steps``, ``policy_status`` and
    ``link_status``.
    """

    if not isinstance(surname, str) or not surname.strip():
        raise ValueError("surname must be a non-empty string")
    selected = list(_SITES) if sites is None else list(sites)
    disabled = set(disabled_sites or ())
    unknown = [key for key in [*selected, *disabled] if key not in _SITES]
    if unknown:
        raise ValueError(f"Unknown search link site(s): {', '.join(sorted(set(unknown)))}")
    fields = _field_values(surname, given, year_from, year_to, place)
    query_text = _query_text(fields)
    links: list[dict[str, Any]] = []
    for key in selected:
        if key in disabled:
            continue
        spec = _SITES[key]
        url, in_link = _build_url(spec, fields, query_text)
        steps = spec["steps"]
        if spec["kind"] == "manual" and query_text:
            steps = f"{steps} Search for: {query_text}."
        links.append(
            {
                "site": key,
                "name": spec["name"],
                "url": url,
                "query_text": query_text,
                "in_link": in_link,
                "manual_steps": steps,
                "policy_status": classify_host(spec["base_url"])["policy_status"],
                "link_status": "manual",
            }
        )
    return links


__all__ = ["build_search_links"]
