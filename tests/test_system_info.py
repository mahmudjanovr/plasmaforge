"""Tests for safe system and KDE Plasma 6 environment inspection."""

from pathlib import Path

from plasmaforge.core.system_info import (
    get_system_info,
    read_kdeglobals_info,
    detect_plasma_version,
)


def test_read_kdeglobals_info_custom(tmp_path: Path) -> None:
    fake_kdeglobals = tmp_path / "kdeglobals"
    content = """
[General]
font=Inter,10,-1,5,400,0,0,0,0,0,0,0,0,0,0,1
fixed=JetBrains Mono,10,-1,5,400,0,0,0,0,0,0,0,0,0,0,1

[KDE]
LookAndFeelPackage=org.kde.breezedark.desktop
"""
    fake_kdeglobals.write_text(content, encoding="utf-8")

    laf, font, fixed = read_kdeglobals_info(fake_kdeglobals)
    assert laf == "org.kde.breezedark.desktop"
    assert font == "Inter"
    assert fixed == "JetBrains Mono"


def test_read_kdeglobals_nonexistent() -> None:
    laf, font, fixed = read_kdeglobals_info(Path("/nonexistent/kdeglobals"))
    assert "Breeze Dark" in laf
    assert "System" in font
    assert "Monospace" in fixed


def test_get_system_info() -> None:
    info = get_system_info()
    assert info.session_type in {"wayland", "x11", "tty"}
    assert info.safe_mode_active is True
    assert isinstance(info.tools_available, dict)
    assert "plasmashell" in info.tools_available
    assert "plasma-apply-colorscheme" in info.tools_available
    assert "plasma-apply-lookandfeel" in info.tools_available
    assert info.qt_version != ""
    assert isinstance(info.to_dict(), dict)


def test_detect_session_type_respects_environment(monkeypatch) -> None:
    from plasmaforge.core.system_info import detect_session_type

    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    assert detect_session_type() == "tty"

    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    assert detect_session_type() == "wayland"

    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    assert detect_session_type() == "x11"


def test_format_diagnostics_report_contains_all_required_sections() -> None:
    from plasmaforge.core.system_info import format_diagnostics_report

    report = format_diagnostics_report()
    assert "KDE Plasma Version" in report
    assert "KDE Frameworks Version" in report
    assert "Qt Version" in report
    assert "plasma-apply-colorscheme" in report
    assert "plasma-apply-lookandfeel" in report
    assert "PlasmaShell D-Bus" in report
    assert "KDE Configuration Directory" in report


def test_missing_kf6_config_does_not_block_live_mode_readiness(monkeypatch) -> None:
    """Absence of kf6-config (not packaged on Arch Linux) must not block Live Mode readiness."""
    from unittest.mock import MagicMock

    from plasmaforge.core.system_info import (
        detect_frameworks_version,
        format_diagnostics_report,
    )

    required_tools = {
        "plasmashell",
        "plasma-apply-colorscheme",
        "plasma-apply-lookandfeel",
        "kwriteconfig6",
        "kreadconfig6",
        "qdbus6",
    }

    monkeypatch.setattr(
        "shutil.which",
        lambda cmd: f"/usr/bin/{cmd}" if cmd in required_tools else None,
    )
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    monkeypatch.setattr(
        "subprocess.check_output",
        lambda args, **kwargs: "plasmashell 6.8.4" if "plasmashell" in args[0] else "kreadconfig6 6.12.0",
    )
    monkeypatch.setattr(
        "subprocess.run",
        lambda args, **kwargs: MagicMock(returncode=0, stdout="", stderr=""),
    )

    # Frameworks version still resolves via kreadconfig6 without kf6-config
    assert detect_frameworks_version() == "6.12.0"

    info = get_system_info()
    assert "kf6-config" not in info.tools_available
    assert set(info.tools_available.keys()) == required_tools
    assert info.missing_tools() == []

    report = format_diagnostics_report(info)
    assert "READY for Live Mode KDE Plasma 6 Wayland validation." in report
    assert "kf6-config" not in report
    assert "KDE Frameworks Version : 6.12.0" in report

    # Real required utilities remain strictly enforced
    info.tools_available["qdbus6"] = False
    report_missing = format_diagnostics_report(info)
    assert "SAFE MODE ONLY" in report_missing
    assert "qdbus6" in report_missing


def test_detect_frameworks_version_arch_pacman_fallback_and_diagnostics(monkeypatch) -> None:
    """Falls back to pacman -Q on Arch Linux and strips pkgrel/epoch cleanly."""
    import subprocess

    from plasmaforge.core.system_info import (
        detect_frameworks_version,
        format_diagnostics_report,
    )

    monkeypatch.setattr(
        "shutil.which",
        lambda cmd: f"/usr/bin/{cmd}" if cmd in {"kreadconfig6", "pacman"} else None,
    )

    def fake_check_output(args, **kwargs):
        if "kreadconfig6" in args[0]:
            raise subprocess.CalledProcessError(1, args)
        if args == ["/usr/bin/pacman", "-Q", "kcoreaddons"]:
            return "kcoreaddons 6.33.0-1\n"
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr("subprocess.check_output", fake_check_output)
    assert detect_frameworks_version() == "6.33.0"

    info = get_system_info()
    report = format_diagnostics_report(info)
    assert "KDE Frameworks Version : 6.33.0" in report

    # Falls through to next Frameworks package if kcoreaddons is missing, and strips epoch
    def fake_kconfig_epoch(args, **kwargs):
        if args == ["/usr/bin/pacman", "-Q", "kconfig"]:
            return "kconfig 1:6.33.0-2.1\n"
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr("subprocess.check_output", fake_kconfig_epoch)
    assert detect_frameworks_version() == "6.33.0"


def test_detect_frameworks_version_arch_pacman_missing_or_malformed(monkeypatch) -> None:
    """Returns 'Unknown' when Frameworks packages are missing or output is malformed."""
    import subprocess

    from plasmaforge.core.system_info import detect_frameworks_version

    monkeypatch.setattr(
        "shutil.which",
        lambda cmd: "/usr/bin/pacman" if cmd == "pacman" else None,
    )

    def fake_missing(args, **kwargs):
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr("subprocess.check_output", fake_missing)
    assert detect_frameworks_version() == "Unknown"

    for bad_output in (
        "",
        "kcoreaddons",
        "kcoreaddons not-a-version",
        "kcoreaddons 6.33.0-",
        "kcoreaddons 6",
        "wrongpkg 6.33.0-1",
        "error: package 'kcoreaddons' was not found",
    ):
        monkeypatch.setattr("subprocess.check_output", lambda args, _o=bad_output, **kw: _o)
        assert detect_frameworks_version() == "Unknown"


def test_detect_frameworks_version_prefers_existing_cli_before_pacman(monkeypatch) -> None:
    """Existing kf6-config / kreadconfig6 detection takes priority over pacman."""
    from plasmaforge.core.system_info import detect_frameworks_version

    called = []

    def fake_check_output(args, **kwargs):
        called.append(args[0])
        if args[0].endswith("kf6-config"):
            return "Qt: 6.12.1\nKDE Frameworks: 6.14.0\nkf6-config: 1.0\n"
        if args[0].endswith("kreadconfig6"):
            return "kreadconfig6 6.15.0\n"
        raise AssertionError(f"Unexpected fallback call: {args}")

    monkeypatch.setattr("subprocess.check_output", fake_check_output)

    monkeypatch.setattr(
        "shutil.which",
        lambda cmd: f"/usr/bin/{cmd}" if cmd in {"kf6-config", "kreadconfig6", "pacman"} else None,
    )
    assert detect_frameworks_version() == "6.14.0"
    assert called == ["/usr/bin/kf6-config"]

    called.clear()
    monkeypatch.setattr(
        "shutil.which",
        lambda cmd: f"/usr/bin/{cmd}" if cmd in {"kreadconfig6", "pacman"} else None,
    )
    assert detect_frameworks_version() == "6.15.0"
    assert called == ["/usr/bin/kreadconfig6"]
