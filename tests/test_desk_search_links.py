from __future__ import annotations

from pathlib import Path

import pytest

from stemma.search_links import build_query, build_search_links, list_sites, validate_https_url

ORIGINAL_ELEVEN = {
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
}
NEW_SITES = {
    "anom",
    "retronews",
    "archives-nationales",
    "ad02",
    "ad60",
    "agatha",
    "ancestry",
    "wiewaswie",
    "freebmd",
}


def test_backwards_compat_default_is_exactly_the_original_eleven() -> None:
    links = build_search_links("Dupont", given="Jean")
    assert len(links) == 11
    assert {link["site"] for link in links} == ORIGINAL_ELEVEN
    for link in links:
        assert set(link) == {
            "site",
            "name",
            "url",
            "query_text",
            "in_link",
            "manual_steps",
            "policy_status",
            "link_status",
        }
        assert link["url"].startswith("https://")
        assert link["link_status"] == "manual"
    remaining = build_search_links("Dupont", disabled_sites=["familysearch", "filae"])
    assert len(remaining) == 9


def test_new_sites_present_and_selectable() -> None:
    sites = list_sites()
    keys = {entry["site"] for entry in sites}
    assert ORIGINAL_ELEVEN <= keys and NEW_SITES <= keys
    assert len(sites) == 20
    for entry in sites:
        assert set(entry) >= {"site", "name", "base_url", "kind", "link_status", "policy_status", "source_origin"}
        assert entry["base_url"].startswith("https://")
        assert entry["source_origin"] == "builtin"
        assert entry["link_status"] in ("manual", "in_use", "tested")
    by_key = {entry["site"]: entry for entry in sites}
    # Honest manual templates: no invented query parameters.
    for key in NEW_SITES:
        assert by_key[key]["kind"] == "manual"
        assert by_key[key]["link_status"] == "manual"
    # Policy classification stays delegated to archive_policy.classify_host.
    assert by_key["anom"]["policy_status"] == "human_only"
    assert by_key["agatha"]["policy_status"] == "allow"
    assert by_key["ancestry"]["policy_status"] == "human_only"
    assert by_key["wiewaswie"]["policy_status"] == "human_only"
    assert by_key["freebmd"]["policy_status"] == "unknown"
    # Explicit selection works and unknown keys still raise.
    selected = build_search_links("Dupont", sites=["anom", "agatha", "freebmd"])
    assert [link["site"] for link in selected] == ["anom", "agatha", "freebmd"]
    assert all(link["in_link"] == [] for link in selected)
    with pytest.raises(ValueError):
        build_search_links("Dupont", sites=["unknown-site"])


def test_validate_https_url_rejects_dangerous_inputs() -> None:
    bad = [
        "http://example.test/",
        "javascript:alert(1)",
        "data:text/html;base64,xxx",
        "ftp://example.test/",
        "https://user:pass@example.test/",
        "https://user@example.test/",
        "https://exa mple.test/",
        " https://example.test/",
        "https://example.test/ ",
        "https://example.test/<script>",
        'https://example.test/"quoted"',
        "https://example.test/\\backslash",
        "https:///no-host",
        "https://localhost/",
        "not-a-url",
        "",
        "   ",
    ]
    for value in bad:
        with pytest.raises(ValueError):
            validate_https_url(value)
    with pytest.raises(ValueError):
        validate_https_url(None)  # type: ignore[arg-type]
    assert validate_https_url("https://example.test/search?q=1") == "https://example.test/search?q=1"
    assert validate_https_url("https://archives.example.test:8443/x") == "https://archives.example.test:8443/x"


def test_custom_search_sites_loaded_from_yaml(tmp_path: Path) -> None:
    from stemma.config import StemmaConfig

    root = tmp_path / "repo"
    root.mkdir()
    (root / "stemma.yaml").write_text(
        "connectors:\n"
        "  custom_search_sites:\n"
        "    mono: https://archives.example.test/search\n"
        "    beau: \n"
        "      name: Beau Portal\n"
        "      base_url: https://beau.example.test/\n"
        "      kind: manual\n",
        encoding="utf-8",
    )
    cfg = StemmaConfig.load(root)
    sites = list_sites(config=cfg)
    custom = {entry["site"]: entry for entry in sites if entry["source_origin"] == "custom"}
    assert set(custom) == {"mono", "beau"}
    assert custom["mono"]["name"] == "mono" and custom["mono"]["kind"] == "manual"
    assert custom["beau"]["name"] == "Beau Portal"
    assert custom["mono"]["policy_status"] == "unknown"  # example.test is not curated
    # Custom sites are selectable and join the default selection with config.
    links = build_search_links("Dupont", config=cfg)
    assert {link["site"] for link in links} == ORIGINAL_ELEVEN | {"mono", "beau"}
    only = build_search_links("Dupont", sites=["mono"], config=cfg)
    assert [link["site"] for link in only] == ["mono"]
    # Invalid custom URLs are refused loudly.
    (root / "stemma.yaml").write_text(
        "connectors:\n  custom_search_sites:\n    bad: http://insecure.example.test/\n", encoding="utf-8"
    )
    bad_cfg = StemmaConfig.load(root)
    with pytest.raises(ValueError):
        list_sites(config=bad_cfg)


def test_policy_overrides_apply_with_config(tmp_path: Path) -> None:
    from stemma.config import StemmaConfig

    root = tmp_path / "repo"
    root.mkdir()
    (root / "stemma.yaml").write_text(
        "connectors:\n  policy_overrides:\n    geneanet.org: allow\n", encoding="utf-8"
    )
    cfg = StemmaConfig.load(root)
    links = build_search_links("Dupont", sites=["geneanet"], config=cfg)
    assert links[0]["policy_status"] == "allow"
    without = build_search_links("Dupont", sites=["geneanet"])
    assert without[0]["policy_status"] == "human_only"


def test_build_query_honesty_in_link_vs_left_out() -> None:
    query = build_query(
        "familysearch",
        {"surname": "Dupont", "given": "Jean", "year_from": 1900, "place": "Commune-Test"},
    )
    assert set(query) == {
        "site",
        "name",
        "url",
        "query_text",
        "in_link",
        "left_out",
        "manual_steps",
        "policy_status",
        "link_status",
        "problems",
        "doubts",
    }
    assert set(query["in_link"]) == {"surname", "given", "year_from", "place"}
    assert query["left_out"] == []
    assert query["policy_status"] == "locked"
    # geneanet encodes only nom/prenom: the rest is honestly left out.
    geneanet = build_query("geneanet", {"surname": "Dupont", "given": "Jean", "year_from": 1900, "place": "X"})
    assert set(geneanet["in_link"]) == {"surname", "given"}
    assert set(geneanet["left_out"]) == {"year_from", "place"}
    assert any("NOT encoded" in doubt for doubt in geneanet["doubts"])
    # Manual sites encode nothing and say so.
    manual = build_query("filae", {"surname": "Dupont", "words": "acte", "event": "birth"})
    assert manual["in_link"] == []
    assert set(manual["left_out"]) == {"surname", "words", "event"}
    assert manual["problems"]
    # Text sites encode the query text, words included.
    delpher = build_query("delpher", {"surname": "Dupont", "words": "incendie"})
    assert "dupont" in delpher["url"].lower() and "incendie" in delpher["url"].lower()
    assert "words" in delpher["in_link"]


def test_build_query_rejects_invalid_input() -> None:
    with pytest.raises(ValueError):
        build_query("geneanet", {"surname": "Dupont", "year_from": 1950, "year_to": 1900})
    with pytest.raises(ValueError):
        build_query("unknown-site", {"surname": "Dupont"})
    with pytest.raises(ValueError):
        build_query("other", {"surname": "Dupont"})  # no url fact
    with pytest.raises(ValueError):
        build_query("other", {"url": "http://insecure.example.test/"})
    with pytest.raises(ValueError):
        build_query("geneanet", "not-a-mapping")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        build_query("geneanet", {"year_from": "abc"})


def test_build_query_other_site_and_url_fact() -> None:
    query = build_query("other", {"url": "https://example.test/record/1", "surname": "Dupont"})
    assert query["url"] == "https://example.test/record/1"
    assert query["site"] == "other"
    assert query["policy_status"] == "unknown"
    assert query["in_link"] == []
    # A url fact on a built-in site wins over the search template.
    direct = build_query("geneanet", {"url": "https://www.geneanet.org/fonds/individus/1", "surname": "Dupont"})
    assert direct["url"] == "https://www.geneanet.org/fonds/individus/1"
    assert direct["policy_status"] == "human_only"
    assert direct["in_link"] == []


def test_build_query_from_to_aliases() -> None:
    query = build_query("familysearch", {"surname": "Dupont", "from": 1900, "to": 1910})
    assert set(query["in_link"]) == {"surname", "year_from", "year_to"}
    assert "1900" in query["url"] and "1910" in query["url"]
