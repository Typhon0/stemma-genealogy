from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
import yaml

from stemma.config import StemmaConfig

VALID_GEDCOM = """0 HEAD
1 SOUR stemma
2 VERS 0.1.0
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME Jean /Dupont/
1 SEX M
1 BIRT
2 DATE 1 JAN 1900
2 PLAC Commune-Test
1 DEAT
2 DATE 1 JAN 1980
0 TRLR
"""


FAMILY_GEDCOM = """0 HEAD
1 SOUR stemma
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME Jean /Dupont/
1 SEX M
1 BIRT
2 DATE 1 JAN 1900
1 FAMS @F1@
0 @I2@ INDI
1 NAME Marie /Martin/
1 SEX F
1 BIRT
2 DATE 1 JAN 1905
1 FAMS @F1@
0 @I3@ INDI
1 NAME Jean /Dupont/
1 BIRT
2 DATE 1 JAN 1935
1 FAMC @F1@
0 @F1@ FAM
1 HUSB @I1@
1 WIFE @I2@
1 CHIL @I3@
1 MARR
2 DATE 1 JAN 1930
0 TRLR
"""


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StemmaConfig:
    monkeypatch.delenv("STEMMA_REPO_ROOT", raising=False)
    root = tmp_path / "repo"
    for relative in ("data", "sources", "individuals", "research", "staging", "state", "data/exports"):
        (root / relative).mkdir(parents=True, exist_ok=True)
    (root / "stemma.yaml").write_text(
        yaml.safe_dump(
            {
                "paths": {
                    "gedcom": "data/tree.ged",
                    "sources": "sources",
                    "index": "sources/INDEX.yaml",
                    "staging": "staging",
                    "state": "state",
                    "journal": "JOURNAL.md",
                    "crops": str(tmp_path / "crops"),
                },
                "connectors": {"min_delay_s": 0, "user_agent": "stemma-genealogy/0.1", "portals": {}},
                "gedcom": {"enforce_lf": True, "forbid_bom": True, "posthumous_days": 300},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (root / "data" / "tree.ged").write_text(VALID_GEDCOM, encoding="utf-8", newline="\n")
    (root / "sources" / "INDEX.yaml").write_text("sources: []\n", encoding="utf-8")
    (root / "JOURNAL.md").write_text("# Synthetic journal\n", encoding="utf-8")
    return StemmaConfig.load(root)


@pytest.fixture
def gedcom_text() -> str:
    return VALID_GEDCOM


@pytest.fixture
def family_gedcom() -> str:
    return FAMILY_GEDCOM


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def image_file(tmp_path: Path) -> Path:
    Image = pytest.importorskip("PIL.Image")
    path = tmp_path / "synthetic.png"
    image = Image.new("RGB", (240, 160), "white")
    for x in range(20, 220, 20):
        for y in range(20, 140, 20):
            image.putpixel((x, y), (0, 0, 0))
    image.save(path)
    return path
