"""Pure synthetic demo mode for the Human Desk (Lot 2).

Creates an isolated temp directory (``tempfile.mkdtemp(prefix="stemma-desk-demo-")``),
seeds it with fictional identities only (``Jean Dupont``, ``Marie Martin``,
``Pierre Moreau``, ``Commune-Test``, ``example.test``), starts the loopback
server against it, and cleans everything up on exit.  Never touches the
user's repository or ``state/``.

The word_crop arbitration preview image is generated on the fly: Pillow
(``PIL.ImageDraw``) when installed, otherwise a minimal ~15-line SVG
fallback.  No binary assets are committed.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any, Sequence

__all__ = ["seed_demo", "run_demo", "DEMO_PREFIX"]

DEMO_PREFIX = "stemma-desk-demo-"

_SYNTHETIC_SCAN_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="480" height="200" viewBox="0 0 480 200">
<rect width="480" height="200" fill="#f4ead8"/>
<rect x="10" y="10" width="460" height="180" fill="none" stroke="#8b5a2b" stroke-width="2"/>
<text x="40" y="80" font-family="Georgia, serif" font-size="36" fill="#2b2620">Dupont</text>
<text x="40" y="140" font-family="Georgia, serif" font-size="36" fill="#2b2620">/ Martin</text>
<text x="40" y="180" font-family="monospace" font-size="14" fill="#6b6257">Commune-Test — registre (synthétique)</text>
</svg>
"""


def _synthetic_scan_png(path: Path) -> str:
    """Render a readable synthetic scan PNG with Pillow; return the MIME."""

    from PIL import Image, ImageDraw

    image = Image.new("RGB", (480, 200), "#f4ead8")
    draw = ImageDraw.Draw(image)
    draw.rectangle([10, 10, 470, 190], outline="#8b5a2b", width=2)
    draw.text((40, 60), "Dupont", fill="#2b2620", font_size=36)
    draw.text((40, 120), "/ Martin", fill="#2b2620", font_size=36)
    draw.text((40, 170), "Commune-Test — registre (synthetique)", fill="#6b6257", font_size=14)
    image.save(path, format="PNG")
    image.close()
    return "image/png"


def _synthetic_scan_svg(path: Path) -> str:
    """Minimal SVG fallback when Pillow is unavailable."""

    path.write_text(_SYNTHETIC_SCAN_SVG, encoding="utf-8")
    return "image/svg+xml"


def generate_synthetic_scan(directory: Path) -> Path:
    """Generate the synthetic scan image; returns the file path.

    Uses Pillow when installed (PNG), otherwise falls back to a minimal
    inline SVG.  No committed binary assets.
    """

    directory.mkdir(parents=True, exist_ok=True)
    png_path = directory / "synthetic-scan.png"
    try:
        _synthetic_scan_png(png_path)
        return png_path
    except ImportError:
        svg_path = directory / "synthetic-scan.svg"
        _synthetic_scan_svg(svg_path)
        return svg_path


def seed_demo(state_dir: str | Path) -> dict[str, Any]:
    """Seed an isolated state directory with synthetic demo data.

    Returns a summary dict of what was created.  Pure synthetic identities
    only: ``Jean Dupont``, ``Marie Martin``, ``Pierre Moreau``,
    ``Commune-Test``, ``example.test``.
    """

    from . import arbitration, desk_store, hitl

    sd = Path(state_dir)
    sd.mkdir(parents=True, exist_ok=True)
    summary: dict[str, Any] = {"state_dir": str(sd), "items": [], "pauses": [], "arbitrations": []}

    # -- 3-4 searches --------------------------------------------------------
    searches = [
        {
            "site": "familysearch",
            "surname": "Dupont",
            "given": "Jean",
            "year_from": 1900,
            "year_to": 1910,
            "place": "Commune-Test",
        },
        {"site": "geneanet", "surname": "Martin", "given": "Marie", "year_from": 1905, "year_to": 1915},
        {"site": "filae", "surname": "Moreau", "given": "Pierre", "place": "Commune-Test"},
        {"site": "gallica", "surname": "Dupont", "words": "faire-part mariage"},
    ]
    for spec in searches:
        item = desk_store.enqueue_search(**spec, state_dir=sd, who="agent")
        summary["items"].append(item["id"])

    # -- 1 outreach letter ---------------------------------------------------
    letter = desk_store.enqueue_search(
        site="ad02",
        task="letter",
        surname="Dupont",
        given="Jean",
        title="Demande de relevé — Commune-Test",
        why="Registre paroissial non numérisé",
        human_because="Courrier postal requis par les AD02",
        state_dir=sd,
        who="agent",
    )
    summary["items"].append(letter["id"])

    # -- 1 decision ----------------------------------------------------------
    decision = desk_store.enqueue_decision(
        title="Quelle graphie retenir pour le nom de la mère ?",
        options=[
            {"label": "Martin", "detail": "Graphie du registre paroissial"},
            {"label": "Martine", "detail": "Graphie de l'état civil"},
            {"label": "Marten", "detail": "Variante fréquente en 1850"},
        ],
        why="Deux actes contradictoires pour le même mariage",
        state_dir=sd,
        who="agent",
    )
    summary["items"].append(decision["id"])

    # -- 1 human lead --------------------------------------------------------
    lead = desk_store.add_lead(
        "Vu dans le registre de Commune-Test, page 42 : mention marginale à vérifier.",
        title="Piste registre Commune-Test p.42",
        state_dir=sd,
    )
    summary["items"].append(lead["id"])

    # -- 1 active HITL pause (viewer login) -----------------------------------
    pause = hitl.record_pause(
        portal="familysearch",
        target="record-search",
        tab_url="https://example.test/familysearch/login",
        reason="viewer_login",
        message="Connexion requise sur FamilySearch pour voir l'image du registre.",
        state_dir=sd,
        refusal_kind="login_wall",
        suggested_links=[
            {"label": "FamilySearch — page de connexion", "url": "https://www.familysearch.org/auth"},
            {"label": "Aide FamilySearch (example.test)", "url": "https://example.test/help"},
        ],
    )
    summary["pauses"].append(pause["pause_id"])

    # -- 1 word_crop arbitration with synthetic preview ----------------------
    scan_path = generate_synthetic_scan(sd / "arbitration-crops")
    entry = arbitration.add_entry(
        "V01-C01",
        "nom_mere",
        "Quelle est la graphie exacte du nom de la mère sur l'acte ?",
        readings=["Martin", "Martine", "Marten"],
        gedcom_consequence="Le nom de la mère sera enregistré dans l'arche GEDCOM",
        kind="word_crop",
        bbox={"x": 0.08, "y": 0.55, "w": 0.5, "h": 0.2, "unit": "normalized"},
        image_path=str(scan_path),
        line_text="épouse de Jean Dupont, née [?Martin|Martine] à Commune-Test",
        reference="Registre paroissial Commune-Test, page 42 (synthétique)",
        state_dir=sd,
        generate_crops=False,
    )
    summary["arbitrations"].append(entry["id"])

    # -- 1 handwriting example on the same entry (galerie « Exemples ») ------
    example_path = generate_synthetic_scan(sd / "arbitration-crops" / "examples")
    arbitration.add_example(
        "V01-C01",
        "Graphie du témoin (synthétique)",
        str(example_path),
        bbox={"x": 0.08, "y": 0.55, "w": 0.5, "h": 0.2, "unit": "normalized"},
        note="Même main, page suivante (synthétique)",
        state_dir=sd,
    )

    return summary


def run_demo(
    *,
    port: int | None = None,
    host: str | None = None,
    auth: str | None = None,
    allowed_hosts: Sequence[str] | None = None,
    open_browser: bool = True,
) -> dict[str, Any]:
    """Seed a temp directory, start the desk server against it, clean up on exit.

    Blocks in the foreground (Ctrl+C to stop).  Returns the seed summary
    after the server stops.  ``host`` / ``auth`` / ``allowed_hosts`` are
    forwarded to ``run_server`` (``None`` keeps the configured defaults).
    """

    from .desk_server import run_server

    demo_dir = Path(tempfile.mkdtemp(prefix=DEMO_PREFIX))
    try:
        summary = seed_demo(demo_dir)
        print(f"Demo directory: {demo_dir}")
        print(f"Seeded: {len(summary['items'])} items, {len(summary['pauses'])} pauses, "
              f"{len(summary['arbitrations'])} arbitrations (synthetic data only)")
        run_server(
            None,
            state_dir=demo_dir,
            port=port,
            host=host,
            auth=auth,
            allowed_hosts=allowed_hosts,
            open_browser=open_browser,
        )
        return summary
    finally:
        shutil.rmtree(demo_dir, ignore_errors=True)
        print(f"Cleaned up {demo_dir}")
