from __future__ import annotations

from pathlib import Path

import pytest

from stemma.cli import main


def test_help_is_available_without_optional_imports(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--help"])
    assert exit_info.value.code == 0
    assert "gedcom-check" in capsys.readouterr().out


def test_init_from_external_cwd_and_base_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("STEMMA_REPO_ROOT", raising=False)
    external = tmp_path / "external"
    external.mkdir()
    monkeypatch.chdir(external)
    destination = tmp_path / "new-repo"
    assert main(["init", str(destination)]) == 0
    assert (destination / "stemma.yaml").is_file()
    assert (destination / "data" / "tree.ged").is_file()
    assert (destination / "sources" / "INDEX.yaml").is_file()
    assert (destination / "hooks" / "pre-commit").stat().st_mode & 0o111
    assert (destination / ".agents" / "mcp_config.json").is_file()
    capsys.readouterr()
    assert main(["--root", str(destination), "gedcom-check"]) == 0
    assert main(["--root", str(destination), "index-check"]) == 0
    assert main(["--root", str(destination), "budget", "init", "--screen", "1"]) == 0
    assert main(["--root", str(destination), "budget", "status"]) == 0


def test_init_refuses_to_overwrite_without_force(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STEMMA_REPO_ROOT", raising=False)
    destination = tmp_path / "repo"
    assert main(["init", str(destination)]) == 0
    assert main(["init", str(destination)]) == 2


def test_gedcom_diff_and_date_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("STEMMA_REPO_ROOT", raising=False)
    before = tmp_path / "before.ged"
    after = tmp_path / "after.ged"
    text = "0 HEAD\n1 GEDC\n2 VERS 5.5.1\n1 CHAR UTF-8\n0 TRLR\n"
    before.write_text(text, encoding="utf-8")
    after.write_text(text, encoding="utf-8")
    assert main(["gedcom-diff", str(before), str(after)]) == 0
    assert '"added": []' in capsys.readouterr().out
    pytest.importorskip("convertdate")
    assert main(["date", "1 Vendémiaire an 1"]) == 0
    # convertdate's French Republican epoch is 22 September 1792.
    assert "1792-09-22" in capsys.readouterr().out
