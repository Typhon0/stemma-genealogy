"""systemd ``--user`` helper for the Human Desk (pure stdlib).

Renders, installs, and inspects a per-user systemd unit that runs
``stemma desk open --no-browser`` in the foreground (``Type=simple``).
There is deliberately NO ``ExecStop``: systemd sends ``SIGTERM`` directly,
and the desk server shuts down lock-free via its ``service_actions()`` loop.
"""

from __future__ import annotations

import getpass
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence

__all__ = [
    "DEFAULT_UNIT_NAME",
    "DeskServiceError",
    "has_linger",
    "install_unit",
    "render_unit",
    "service_status",
    "uninstall_unit",
    "unit_path",
]

DEFAULT_UNIT_NAME = "stemma-desk"
_UNIT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,48}$")
# Characters safe unquoted in a systemd unit value (after %% doubling).
_SAFE_SYSTEMD_RE = re.compile(r"[A-Za-z0-9_.,:/@+=,%:-]+")
# Hosts that do NOT need network-online.target (wildcard or loopback binds).
_NON_FIXED_HOSTS = frozenset({"", "127.0.0.1", "0.0.0.0", "localhost", "::", "::1"})


class DeskServiceError(RuntimeError):
    """Raised when a systemd user-unit operation is invalid or impossible."""


def _validate_unit_name(name: str) -> str:
    value = str(name or "").strip()
    if not _UNIT_NAME_RE.fullmatch(value):
        raise DeskServiceError(
            f"invalid unit name {value!r}: must match ^[a-z0-9][a-z0-9_-]{{0,48}}$ (e.g. {DEFAULT_UNIT_NAME})"
        )
    return value


def _quote_systemd(value: str) -> str:
    """Quote one systemd unit value: double ``%`` -> ``%%``, quote specials.

    Used on BOTH ``WorkingDirectory`` and every ``ExecStart`` argument, so a
    repo path with spaces or a literal percent sign survives unit parsing.
    """

    text = str(value).replace("%", "%%")
    if text and _SAFE_SYSTEMD_RE.fullmatch(text):
        return text
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def render_unit(
    *,
    repo_root: str | Path,
    port: int = 8865,
    host: str | None = None,
    no_ticket: bool = False,
    allow_hosts: Sequence[str] | None = None,
    lan: bool = False,
    python_executable: str | None = None,
) -> str:
    """Render a systemd ``--user`` unit for ``stemma desk open``.

    ``After=network-online.target`` (+ ``Wants=``) is emitted only when the
    bind host is a fixed non-wildcard address; loopback/wildcard binds use
    ``After=network.target``.  NO ``ExecStop``: systemd sends ``SIGTERM``
    directly and the desk stops lock-free.
    """

    root = str(Path(repo_root).expanduser().resolve())
    executable = str(python_executable or sys.executable)
    effective_host = str(host).strip() if host else ("0.0.0.0" if lan else "127.0.0.1")
    fixed_host = effective_host not in _NON_FIXED_HOSTS
    network_target = "network-online.target" if fixed_host else "network.target"
    args = [
        executable,
        "-m",
        "stemma.cli",
        "desk",
        "open",
        "--root",
        root,
        "--no-browser",
        "--port",
        str(int(port)),
    ]
    if host:
        args.extend(["--host", str(host)])
    if no_ticket:
        args.append("--no-ticket")
    for extra in allow_hosts or ():
        args.extend(["--allow-host", str(extra)])
    if lan:
        args.append("--lan")
    exec_start = " ".join(_quote_systemd(arg) for arg in args)
    lines = [
        "[Unit]",
        "Description=Stemma Human Desk (stemma desk open)",
        f"After={network_target}",
    ]
    if fixed_host:
        lines.append(f"Wants={network_target}")
    lines.extend(
        [
            "",
            "[Service]",
            "Type=simple",
            f"WorkingDirectory={_quote_systemd(root)}",
            "Environment=PYTHONUNBUFFERED=1",
            f"ExecStart={exec_start}",
            "Restart=on-failure",
            "RestartSec=3",
            "TimeoutStopSec=10",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )
    return "\n".join(lines)


def has_linger(user: str | None = None) -> bool:
    """True when systemd linger is enabled for *user* (default: current user)."""

    username = str(user or getpass.getuser())
    return Path(f"/var/lib/systemd/linger/{username}").exists()


def unit_path(name: str) -> Path:
    """User unit path, respecting ``XDG_CONFIG_HOME`` (default ``~/.config``)."""

    validated = _validate_unit_name(name)
    config_home = os.environ.get("XDG_CONFIG_HOME")
    base = Path(config_home).expanduser() if config_home else Path.home() / ".config"
    return base / "systemd" / "user" / f"{validated}.service"


def _enable_command(name: str) -> str:
    return f"systemctl --user daemon-reload && systemctl --user enable --now {name}.service"


def install_unit(
    *,
    repo_root: str | Path,
    name: str = DEFAULT_UNIT_NAME,
    port: int = 8865,
    host: str | None = None,
    no_ticket: bool = False,
    allow_hosts: Sequence[str] | None = None,
    lan: bool = False,
    enable: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Write the user unit atomically; optionally daemon-reload + enable --now.

    With ``enable=False`` (or ``dry_run=True``) nothing is executed and the
    exact ``systemctl --user daemon-reload && systemctl --user enable --now
    <name>.service`` command is returned for the human to run.
    """

    validated = _validate_unit_name(name)
    if enable and not dry_run:
        if not sys.platform.startswith("linux"):
            raise DeskServiceError("systemd user services are only supported on Linux")
        if shutil.which("systemctl") is None:
            raise DeskServiceError("systemctl not found; cannot enable the user service")
    content = render_unit(
        repo_root=repo_root,
        port=port,
        host=host,
        no_ticket=no_ticket,
        allow_hosts=allow_hosts,
        lan=lan,
    )
    path = unit_path(validated)
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{os.getpid()}.part")
        try:
            temporary.write_text(content, encoding="utf-8")
            os.replace(temporary, path)
        finally:
            if temporary.exists():
                temporary.unlink()
    result: dict[str, Any] = {
        "name": validated,
        "unit_path": str(path),
        "dry_run": bool(dry_run),
        "written": not dry_run,
        "enabled": False,
        "enable_command": _enable_command(validated),
        "unit": content,
    }
    if enable and not dry_run:
        systemctl = shutil.which("systemctl")
        assert systemctl is not None  # guaranteed by the check above
        for argv in (
            [systemctl, "--user", "daemon-reload"],
            [systemctl, "--user", "enable", "--now", f"{validated}.service"],
        ):
            completed = subprocess.run(argv, capture_output=True, text=True, check=False)
            if completed.returncode != 0:
                raise DeskServiceError(
                    f"{' '.join(argv)} failed: {completed.stderr.strip() or completed.stdout.strip()}"
                )
        result["enabled"] = True
    if not has_linger():
        user = getpass.getuser()
        result["linger_warning"] = (
            f"Lingering is disabled for {user}: the desk stops at logout. "
            f"Run: loginctl enable-linger {user}"
        )
    return result


def uninstall_unit(name: str = DEFAULT_UNIT_NAME, *, dry_run: bool = False) -> dict[str, Any]:
    """Disable ``--now`` + remove the user unit (best effort, read-only if dry)."""

    validated = _validate_unit_name(name)
    path = unit_path(validated)
    result: dict[str, Any] = {
        "name": validated,
        "unit_path": str(path),
        "dry_run": bool(dry_run),
        "removed": False,
    }
    if dry_run:
        result["installed"] = path.is_file()
        return result
    systemctl = shutil.which("systemctl")
    if systemctl is not None:
        subprocess.run(
            [systemctl, "--user", "disable", "--now", f"{validated}.service"],
            capture_output=True,
            text=True,
            check=False,
        )
        subprocess.run([systemctl, "--user", "daemon-reload"], capture_output=True, text=True, check=False)
    if path.is_file():
        path.unlink()
        result["removed"] = True
    return result


def service_status(name: str = DEFAULT_UNIT_NAME) -> dict[str, Any]:
    """Read-only ``systemctl --user status`` summary for the unit."""

    validated = _validate_unit_name(name)
    path = unit_path(validated)
    result: dict[str, Any] = {"name": validated, "unit_path": str(path), "installed": path.is_file()}
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        result["active"] = False
        result["error"] = "systemctl not found"
        return result
    completed = subprocess.run(
        [systemctl, "--user", "status", f"{validated}.service"],
        capture_output=True,
        text=True,
        check=False,
    )
    output = ((completed.stdout or "") + (completed.stderr or "")).strip()
    result["returncode"] = completed.returncode
    result["active"] = completed.returncode == 0
    result["output"] = output[:4000]
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("Active:"):
            result["active_line"] = stripped
            break
    return result
