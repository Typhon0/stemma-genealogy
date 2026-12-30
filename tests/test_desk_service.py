"""Tests for the systemd --user helper (stemma.desk_service) and its CLI wiring."""

from __future__ import annotations

import getpass
from pathlib import Path

import pytest

from stemma import cli, desk_service
from stemma.desk_service import (
    DeskServiceError,
    _quote_systemd,
    has_linger,
    install_unit,
    render_unit,
    service_status,
    uninstall_unit,
    unit_path,
)

# ---------------------------------------------------------------------------
# Unit rendering
# ---------------------------------------------------------------------------


def test_render_unit_basic_loopback() -> None:
    unit = render_unit(repo_root="/home/dev/repo", port=8865)
    assert "-m stemma.cli" in unit
    assert "desk open" in unit
    assert "--no-browser" in unit
    assert "--root /home/dev/repo" in unit
    assert "--port 8865" in unit
    assert "WorkingDirectory=/home/dev/repo" in unit
    assert "Environment=PYTHONUNBUFFERED=1" in unit
    assert "Type=simple" in unit
    assert "Restart=on-failure" in unit
    assert "RestartSec=3" in unit
    assert "TimeoutStopSec=10" in unit
    assert "WantedBy=default.target" in unit
    assert "After=network.target" in unit
    assert "network-online.target" not in unit
    # NO ExecStop: systemd sends SIGTERM directly (lock-free shutdown).
    assert "ExecStop" not in unit


def test_render_unit_fixed_ip_uses_network_online() -> None:
    unit = render_unit(repo_root="/r", host="192.168.1.42", no_ticket=True)
    assert "After=network-online.target" in unit
    assert "Wants=network-online.target" in unit
    assert "--host 192.168.1.42" in unit
    assert "--no-ticket" in unit


def test_render_unit_loopback_and_wildcard_use_network_target() -> None:
    for host in ("127.0.0.1", "0.0.0.0", "localhost", "::", "::1"):
        unit = render_unit(repo_root="/r", host=host)
        assert "After=network.target" in unit, host
        assert "network-online" not in unit, host


def test_render_unit_lan_and_allow_hosts() -> None:
    unit = render_unit(repo_root="/r", lan=True, allow_hosts=["devbox.local"])
    assert "--lan" in unit
    assert "--allow-host devbox.local" in unit
    assert "After=network.target" in unit  # 0.0.0.0 is a wildcard bind


def test_quote_systemd_percent_and_spaces() -> None:
    assert _quote_systemd("/plain/path") == "/plain/path"
    assert _quote_systemd("/100%") == "/100%%"
    assert _quote_systemd("/with space") == '"/with space"'
    assert _quote_systemd('a"b') == '"a\\"b"'
    unit = render_unit(repo_root="/home/dev/my 100% repo")
    assert 'WorkingDirectory="/home/dev/my 100%% repo"' in unit
    assert '--root "/home/dev/my 100%% repo"' in unit


# ---------------------------------------------------------------------------
# Unit name validation + paths
# ---------------------------------------------------------------------------


def test_invalid_unit_names_rejected() -> None:
    for bad in ("", "Upper", "-lead", "a" * 50, "with space", "dot.name", "../x", "a/b"):
        with pytest.raises(DeskServiceError):
            unit_path(bad)
    assert unit_path("stemma-desk").name == "stemma-desk.service"
    assert unit_path("a" * 49).name == f"{'a' * 49}.service"
    assert unit_path("my-desk_2").name == "my-desk_2.service"


def test_unit_path_respects_xdg_config_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert unit_path("stemma-desk") == tmp_path / "xdg" / "systemd" / "user" / "stemma-desk.service"
    monkeypatch.delenv("XDG_CONFIG_HOME")
    assert unit_path("stemma-desk") == Path.home() / ".config" / "systemd" / "user" / "stemma-desk.service"


def test_has_linger_matches_linger_file_existence() -> None:
    user = getpass.getuser()
    expected = Path(f"/var/lib/systemd/linger/{user}").exists()
    assert has_linger() is expected
    assert has_linger("definitely-not-a-real-user-xyz") is False


# ---------------------------------------------------------------------------
# install / uninstall / status
# ---------------------------------------------------------------------------


def test_install_unit_dry_run_writes_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    result = install_unit(repo_root="/home/dev/repo", dry_run=True)
    assert result["dry_run"] is True
    assert result["written"] is False
    assert result["enabled"] is False
    assert not (tmp_path / "xdg" / "systemd" / "user" / "stemma-desk.service").exists()
    assert result["enable_command"] == (
        "systemctl --user daemon-reload && systemctl --user enable --now stemma-desk.service"
    )
    assert "ExecStart" in result["unit"]


def test_install_unit_writes_atomically(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    result = install_unit(repo_root="/home/dev/repo", port=9999)
    path = tmp_path / "xdg" / "systemd" / "user" / "stemma-desk.service"
    assert path.is_file()
    assert "--port 9999" in path.read_text(encoding="utf-8")
    assert result["written"] is True and result["enabled"] is False
    assert not list(path.parent.glob("*.part"))  # no leftover temporary files


def test_install_unit_linger_warning(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(desk_service, "has_linger", lambda user=None: False)
    result = install_unit(repo_root="/r", dry_run=True)
    assert "linger_warning" in result
    assert "loginctl enable-linger" in result["linger_warning"]
    monkeypatch.setattr(desk_service, "has_linger", lambda user=None: True)
    result = install_unit(repo_root="/r", dry_run=True)
    assert "linger_warning" not in result


def test_install_unit_enable_requires_linux_and_systemctl(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(desk_service.sys, "platform", "darwin")
    with pytest.raises(DeskServiceError, match="Linux"):
        install_unit(repo_root="/r", enable=True)
    monkeypatch.setattr(desk_service.sys, "platform", "linux")
    monkeypatch.setattr(desk_service.shutil, "which", lambda name: None)
    with pytest.raises(DeskServiceError, match="systemctl"):
        install_unit(repo_root="/r", enable=True)


def test_install_unit_enable_runs_systemctl(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    calls: list[list[str]] = []

    class _Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(argv: list[str], **kwargs: object) -> _Result:
        calls.append(list(argv))
        return _Result()

    monkeypatch.setattr(desk_service.subprocess, "run", fake_run)
    monkeypatch.setattr(desk_service.shutil, "which", lambda name: "/usr/bin/systemctl")
    monkeypatch.setattr(desk_service, "has_linger", lambda user=None: True)
    result = install_unit(repo_root="/r", enable=True)
    assert result["enabled"] is True
    assert calls[0] == ["/usr/bin/systemctl", "--user", "daemon-reload"]
    assert calls[1] == ["/usr/bin/systemctl", "--user", "enable", "--now", "stemma-desk.service"]


def test_uninstall_unit_removes_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(desk_service.shutil, "which", lambda name: None)
    install_unit(repo_root="/r")
    path = unit_path("stemma-desk")
    assert path.is_file()
    result = uninstall_unit("stemma-desk")
    assert result["removed"] is True
    assert not path.exists()


def test_uninstall_unit_dry_run_keeps_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(desk_service.shutil, "which", lambda name: None)
    install_unit(repo_root="/r")
    path = unit_path("stemma-desk")
    result = uninstall_unit("stemma-desk", dry_run=True)
    assert result["removed"] is False
    assert result["installed"] is True
    assert path.is_file()


def test_service_status_without_systemctl(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(desk_service.shutil, "which", lambda name: None)
    result = service_status("stemma-desk")
    assert result["installed"] is False
    assert result["active"] is False
    assert "error" in result


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------


def test_cli_desk_service_install_dry_run(config, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(desk_service, "has_linger", lambda user=None: True)
    exit_code = cli.main(["desk", "service", "install", "--dry-run", "--root", str(config.root)])
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "stemma-desk" in out
    assert "enable_command" in out
    assert not (tmp_path / "xdg" / "systemd" / "user" / "stemma-desk.service").exists()


def test_cli_desk_service_rejects_invalid_name(config, capsys) -> None:
    exit_code = cli.main(["desk", "service", "status", "--name", "Bad Name", "--root", str(config.root)])
    assert exit_code == 2
    assert "invalid unit name" in capsys.readouterr().err
