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

The declarative ``_SITES`` registry holds the original eleven portals plus
extra FR/BE and international portals.  ``build_search_links()`` keeps its
exact historical default (the original eleven keys) so existing callers and
tests are unaffected; the additional keys are selectable explicitly by name
and are always listed by :func:`list_sites`.  Repository-specific portals
come from ``connectors.custom_search_sites`` (single config key) and are
validated with :func:`validate_https_url`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Sequence
from urllib.parse import urlencode, urlsplit

from .archive_policy import classify_host

_FIELD_ORDER = ("surname", "given", "year_from", "year_to", "place")
_QUERY_FIELD_ORDER = ("surname", "given", "year_from", "year_to", "place", "words", "event")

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
    # -- Additional FR/BE + international portals (Lot 1) -------------------
    # Query parameter syntax is NOT verified for these portals, so every one
    # is honestly declared ``kind: "manual"`` / ``link_status: "manual"``:
    # only the public base URL is encoded, never an invented parameter.
    "anom": {
        "name": "ANOM (Archives nationales d'outre-mer)",
        "base_url": "https://recherche-anom.culture.gouv.fr/",
        "kind": "manual",
        "steps": "Open the ANOM portal in a browser and use the 'Rechercher' form (name, date, place).",
    },
    "retronews": {
        "name": "RetroNews (BnF)",
        "base_url": "https://www.retronews.fr/",
        "kind": "manual",
        "steps": "Open RetroNews in a browser and use the newspaper search form (name, date, paper).",
    },
    "archives-nationales": {
        "name": "Archives nationales (SIV)",
        "base_url": "https://www.siv.archives-nationales.culture.gouv.fr/",
        "kind": "manual",
        "steps": "Open the SIV portal in a browser and use the search form.",
    },
    "ad02": {
        "name": "Archives départementales de l'Aisne (AD02)",
        "base_url": "https://archives.aisne.fr/",
        "kind": "manual",
        "steps": "Open the AD02 site in a browser and use the 'Rechercher' form (registers by place and year).",
    },
    "ad60": {
        "name": "Archives départementales de l'Oise (AD60)",
        "base_url": "https://archives.oise.fr/",
        "kind": "manual",
        "steps": "Open the AD60 site in a browser and use the search form (registers by place and year).",
    },
    "agatha": {
        "name": "Agatha (Belgian State Archives)",
        "base_url": "https://agatha.arch.be/",
        "kind": "manual",
        "steps": "Open Agatha in a browser and use the search form (name, place, register).",
    },
    "ancestry": {
        "name": "Ancestry",
        "base_url": "https://www.ancestry.com/search/",
        "kind": "manual",
        "steps": "Open the Ancestry search page in a browser, sign in if prompted, and review matches manually.",
    },
    "wiewaswie": {
        "name": "WieWasWie",
        "base_url": "https://www.wiewaswie.nl/nl/zoeken/",
        "kind": "manual",
        "steps": "Open WieWasWie in a browser and use the 'Zoeken' search form (name, place, year).",
    },
    "freebmd": {
        "name": "FreeBMD",
        "base_url": "https://www.freebmd.org.uk/cgi/search.pl",
        "kind": "manual",
        "steps": "Open FreeBMD in a browser and fill in the search form (surname, given, district, years).",
    },
}

# The historical default selection of ``build_search_links()``: exactly the
# original eleven keys, so existing callers keep their exact output shape.
# Additional registry keys are opt-in via an explicit ``sites=[...]`` list.
_DEFAULT_SITE_KEYS = (
    "familysearch",
    "geneanet",
    "filae",
    "gallica",
    "open_archives",
    "delpher",
    "belgicapress",
    "antenati",
    "matricula",
    "archion",
    "findagrave",
)

_FORBIDDEN_URL_CHARS = set('<>"\\')


def validate_https_url(url: str) -> str:
    """Validate a strict ``https://`` URL and return it stripped.

    Rejects ``http://`` and non-HTTP schemes (``javascript:``, ``data:``,
    ...), embedded credentials, any whitespace, the characters ``<`` ``>``
    ``"`` ``\\``, and URLs with a missing or invalid hostname.  Raises
    ``ValueError`` on invalid input; the returned URL is safe to embed in
    HTML attributes and JSON payloads.
    """

    if not isinstance(url, str):
        raise ValueError(f"URL must be a string, got {type(url).__name__}")
    text = url.strip()
    if not text:
        raise ValueError("URL must be a non-empty string")
    if text != url:
        raise ValueError(f"URL must not carry leading/trailing whitespace: {url!r}")
    if any(char.isspace() for char in text):
        raise ValueError(f"URL must not contain whitespace: {url!r}")
    bad = _FORBIDDEN_URL_CHARS.intersection(text)
    if bad:
        raise ValueError(f"URL contains forbidden character(s) {sorted(bad)}: {url!r}")
    try:
        parts = urlsplit(text)
        host = parts.hostname or ""
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"URL is malformed: {url!r} ({exc})") from exc
    if parts.scheme != "https":
        raise ValueError(f"URL must use the https:// scheme: {url!r}")
    if parts.username is not None or parts.password is not None:
        raise ValueError(f"URL must not embed credentials: {url!r}")
    if not host or "." not in host:
        raise ValueError(f"URL must have a valid hostname: {url!r}")
    if port is not None and not (0 < port < 65536):
        raise ValueError(f"URL has an invalid port: {url!r}")
    return text


def _resolve_config(config: Any) -> Any:
    """Return a StemmaConfig for *config* (None, config, or a repo path)."""

    if config is None:
        return None
    from .config import StemmaConfig

    if isinstance(config, StemmaConfig):
        return config
    return StemmaConfig.load(config)


def _custom_sites(config: Any) -> dict[str, dict[str, Any]]:
    """Normalize ``connectors.custom_search_sites`` into site specs.

    Each value is either a bare ``https://`` URL string (a ``manual`` site
    named after its key) or a mapping with ``base_url`` plus optional
    ``name``, ``kind``, ``params``/``param``/``prefix``/``wrap`` and
    ``steps``.  Every custom ``base_url`` is validated with
    :func:`validate_https_url`; invalid entries raise ``ValueError``.
    """

    cfg = _resolve_config(config)
    if cfg is None:
        return {}
    connectors = cfg.connectors if isinstance(cfg.connectors, Mapping) else {}
    raw = connectors.get("custom_search_sites", {})
    if not isinstance(raw, Mapping):
        raise ValueError("connectors.custom_search_sites must be a mapping of key -> URL or spec")
    sites: dict[str, dict[str, Any]] = {}
    for key, value in raw.items():
        site_key = str(key).strip()
        if not site_key:
            raise ValueError("connectors.custom_search_sites keys must be non-empty")
        if isinstance(value, str):
            spec: dict[str, Any] = {"base_url": value}
        elif isinstance(value, Mapping):
            spec = dict(value)
        else:
            raise ValueError(f"Custom search site {site_key!r} must be a URL string or a mapping")
        base_url = spec.get("base_url", spec.get("url"))
        if not isinstance(base_url, str):
            raise ValueError(f"Custom search site {site_key!r} requires a 'base_url' string")
        spec["base_url"] = validate_https_url(base_url)
        spec.setdefault("name", site_key)
        spec.setdefault("kind", "manual")
        spec.setdefault("link_status", "manual")
        if spec["kind"] not in {"fields", "text", "manual"}:
            raise ValueError(f"Custom search site {site_key!r} has an invalid kind: {spec['kind']!r}")
        spec.setdefault(
            "steps",
            "Open this search page in a browser and complete the on-site search form manually.",
        )
        sites[site_key] = spec
    return sites


def _all_sites(config: Any = None) -> dict[str, dict[str, Any]]:
    """Built-in registry merged with repository-custom sites (custom wins)."""

    merged = dict(_SITES)
    merged.update(_custom_sites(config))
    return merged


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
            value = fields.get(field, "")
            if value:
                params.append((url_name, value))
                in_link.append(field)
    elif kind == "text" and query_text:
        text = spec.get("wrap", "{text}").format(text=query_text)
        params.append((spec["param"], text))
        in_link = [field for field in _FIELD_ORDER if fields.get(field)]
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
    config: Any = None,
) -> list[dict[str, Any]]:
    """Build pre-filled human search URLs for the given person fields.

    ``sites`` restricts the output to the named site keys; ``disabled_sites``
    excludes keys.  Unknown keys raise ``ValueError``.  Each item carries
    ``site``, ``name``, ``url``, ``query_text``, ``in_link`` (fields actually
    encoded in the URL), ``manual_steps``, ``policy_status`` and
    ``link_status``.

    The default selection is exactly the historical eleven built-in keys.
    When ``config`` is supplied, ``connectors.policy_overrides`` apply to
    ``policy_status`` and ``connectors.custom_search_sites`` become
    selectable by key (and join the default selection), so repository-specific
    portals apply transparently with no schema change.
    """

    if not isinstance(surname, str) or not surname.strip():
        raise ValueError("surname must be a non-empty string")
    registry = _all_sites(config)
    custom_keys = set(_custom_sites(config))
    if sites is None:
        selected = [*_DEFAULT_SITE_KEYS, *sorted(custom_keys)]
    else:
        selected = list(sites)
    disabled = set(disabled_sites or ())
    unknown = [key for key in [*selected, *disabled] if key not in registry]
    if unknown:
        raise ValueError(f"Unknown search link site(s): {', '.join(sorted(set(unknown)))}")
    fields = _field_values(surname, given, year_from, year_to, place)
    query_text = _query_text(fields)
    links: list[dict[str, Any]] = []
    for key in selected:
        if key in disabled:
            continue
        spec = registry[key]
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
                "policy_status": classify_host(spec["base_url"], config=config)["policy_status"],
                "link_status": spec.get("link_status", "manual"),
            }
        )
    return links


def list_sites(*, config: Any = None) -> list[dict[str, Any]]:
    """List every built-in and custom search site with honest metadata.

    Each entry carries ``site``, ``name``, ``base_url``, ``kind``,
    ``link_status``, ``policy_status`` (via
    :func:`stemma.archive_policy.classify_host`, so ``policy_overrides``
    apply), ``source_origin`` (``"builtin"`` or ``"custom"``) and
    ``manual_steps``.  Custom site URLs are validated with
    :func:`validate_https_url`.
    """

    entries: list[dict[str, Any]] = []
    for key, spec in _SITES.items():
        entries.append(_site_entry(key, spec, "builtin", config))
    for key, spec in _custom_sites(config).items():
        entries.append(_site_entry(key, spec, "custom", config))
    return entries


def _site_entry(key: str, spec: Mapping[str, Any], origin: str, config: Any) -> dict[str, Any]:
    return {
        "site": key,
        "name": str(spec.get("name", key)),
        "base_url": str(spec["base_url"]),
        "kind": str(spec.get("kind", "manual")),
        "link_status": str(spec.get("link_status", "manual")),
        "policy_status": classify_host(str(spec["base_url"]), config=config)["policy_status"],
        "source_origin": origin,
        "manual_steps": str(spec.get("steps", "")),
    }


def _fact_text(facts: Mapping[str, Any], *names: str) -> str:
    """Return the first non-empty string fact among *names*, stripped."""

    for name in names:
        value = facts.get(name)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _fact_year(facts: Mapping[str, Any], *names: str) -> int | None:
    """Return the first integer year fact among *names* (``None`` if absent)."""

    for name in names:
        value = facts.get(name)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        if isinstance(value, bool):
            raise ValueError(f"Fact {name!r} must be a year integer, got {value!r}")
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Fact {name!r} must be a year integer, got {value!r}") from exc
    return None


def build_query(site: str, facts: Mapping[str, Any], *, config: Any = None) -> dict[str, Any]:
    """Build one validated search query dict for *site* from *facts*.

    ``site`` is a built-in key, a ``connectors.custom_search_sites`` key, or
    the pseudo-site ``"other"`` (which requires a ``url`` fact pointing at the
    exact public page).  Accepted facts: ``surname``, ``given``,
    ``year_from`` (or ``from``), ``year_to`` (or ``to``), ``place``,
    ``words``, ``event`` and ``url`` (validated with
    :func:`validate_https_url`).  Reversed date ranges
    (``year_from > year_to``) and invalid URLs are rejected with
    ``ValueError``.

    The result carries ``site``, ``name``, ``url``, ``query_text``,
    ``in_link`` (ONLY fields actually encoded in ``url``), ``left_out``
    (provided fields NOT encoded), ``manual_steps``, ``policy_status``,
    ``link_status``, ``problems`` and ``doubts`` — an honest description of
    what a human still has to do by hand.
    """

    if not isinstance(facts, Mapping):
        raise ValueError("facts must be a mapping of search fields")
    site_key = str(site).strip()
    if not site_key:
        raise ValueError("site must be a non-empty key")
    year_from = _fact_year(facts, "year_from", "from")
    year_to = _fact_year(facts, "year_to", "to")
    if year_from is not None and year_to is not None and year_from > year_to:
        raise ValueError(f"Reversed date range: year_from ({year_from}) is after year_to ({year_to})")
    record_url = _fact_text(facts, "url")
    if record_url:
        record_url = validate_https_url(record_url)
    fields = _field_values(
        _fact_text(facts, "surname"),
        _fact_text(facts, "given"),
        year_from,
        year_to,
        _fact_text(facts, "place"),
    )
    words = _fact_text(facts, "words")
    event = _fact_text(facts, "event")
    all_fields = {**fields, "words": words, "event": event}
    provided = [name for name in _QUERY_FIELD_ORDER if all_fields.get(name)]
    query_text = _query_text(fields)
    if words:
        query_text = f"{query_text} {words}".strip()

    problems: list[str] = []
    doubts: list[str] = []
    if site_key == "other":
        if not record_url:
            raise ValueError("site 'other' requires a 'url' fact naming the exact public page")
        name = "Other (human-provided URL)"
        url = record_url
        in_link: list[str] = []
        steps = "Open the provided URL in a browser and review the page manually."
        link_status = "manual"
        doubts.append("Direct human-provided URL; no search template is applied.")
    else:
        registry = _all_sites(config)
        if site_key not in registry:
            raise ValueError(f"Unknown search site: {site_key!r}")
        spec = registry[site_key]
        name = str(spec.get("name", site_key))
        link_status = str(spec.get("link_status", "manual"))
        if record_url:
            # A specific record page wins over the search template; the
            # search fields stay visible as query_text for the human.
            url = record_url
            in_link = []
            steps = str(spec.get("steps", ""))
            doubts.append("A specific record URL was provided; search fields are NOT encoded in it.")
        else:
            url, in_link = _build_url(spec, fields, query_text)
            steps = str(spec.get("steps", ""))
            if spec["kind"] == "manual" and query_text:
                steps = f"{steps} Search for: {query_text}."
            if spec["kind"] == "text" and words:
                # ``words`` rode along inside the encoded query text.
                if "words" not in in_link:
                    in_link = [*in_link, "words"]
        if spec["kind"] == "manual" and provided:
            problems.append(
                f"Site {site_key!r} encodes no fields in its URL; a human must re-type the query on-site."
            )
    left_out = [name for name in provided if name not in in_link]
    if not query_text and not record_url:
        problems.append("No search field was provided; the query text is empty.")
    if left_out:
        doubts.append("Provided field(s) NOT encoded in the URL: " + ", ".join(left_out) + ".")
    if link_status == "manual":
        doubts.append("link_status is 'manual': confirm the link in a browser before relying on it.")
    return {
        "site": site_key,
        "name": name,
        "url": url,
        "query_text": query_text,
        "in_link": in_link,
        "left_out": left_out,
        "manual_steps": steps,
        "policy_status": classify_host(url, config=config)["policy_status"],
        "link_status": link_status,
        "problems": problems,
        "doubts": doubts,
    }


__all__ = [
    "build_query",
    "build_search_links",
    "list_sites",
    "validate_https_url",
]
