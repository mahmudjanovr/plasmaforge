"""Safe, non-destructive system and KDE Plasma 6 environment inspection."""

from __future__ import annotations

import configparser
import os
import platform
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

KDE_CONFIG_FILENAMES = (
    "kdeglobals",
    "plasmarc",
    "plasma-org.kde.plasma.desktop-appletsrc",
    "kwinrc",
    "kglobalshortcutsrc",
    "kcminputrc",
)


@dataclass
class SystemInfo:
    """Snapshot of host and KDE Plasma 6 environment."""

    plasma_version: str
    qt_version: str
    session_type: str
    desktop_environment: str
    distribution: str
    kernel_version: str
    architecture: str
    active_look_and_feel: str
    active_font: str
    active_fixed_font: str
    tools_available: Dict[str, bool]
    is_plasma_6: bool
    safe_mode_active: bool
    frameworks_version: str = "Unknown"
    dbus_available: bool = False
    plasmashell_dbus_ready: bool = False
    config_root: str = ""
    config_files_present: Dict[str, bool] = field(default_factory=dict)

    def missing_tools(self) -> List[str]:
        """Return names of KDE utilities currently unavailable on this host."""
        return [name for name, ok in self.tools_available.items() if not ok]

    def to_dict(self) -> Dict[str, object]:
        return {
            "plasma_version": self.plasma_version,
            "frameworks_version": self.frameworks_version,
            "qt_version": self.qt_version,
            "session_type": self.session_type,
            "desktop_environment": self.desktop_environment,
            "distribution": self.distribution,
            "kernel_version": self.kernel_version,
            "architecture": self.architecture,
            "active_look_and_feel": self.active_look_and_feel,
            "active_font": self.active_font,
            "active_fixed_font": self.active_fixed_font,
            "tools_available": self.tools_available,
            "missing_tools": self.missing_tools(),
            "is_plasma_6": self.is_plasma_6,
            "safe_mode_active": self.safe_mode_active,
            "dbus_available": self.dbus_available,
            "plasmashell_dbus_ready": self.plasmashell_dbus_ready,
            "config_root": self.config_root,
            "config_files_present": self.config_files_present,
        }


def detect_plasma_version() -> str:
    """Safely detect KDE Plasma version using standard command or file inspection."""
    plasmashell_bin = shutil.which("plasmashell")
    if plasmashell_bin:
        try:
            output = subprocess.check_output(
                [plasmashell_bin, "--version"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
            ).strip()
            # Typically returns "plasmashell 6.2.5"
            match = re.search(r"(\d+\.\d+(?:\.\d+)?)", output)
            if match:
                return match.group(1)
        except Exception:
            pass

    return "Unknown"


def detect_frameworks_version() -> str:
    """Safely detect KDE Frameworks 6 version without modifying system state."""
    for binary, args in (
        ("kf6-config", ["--version"]),
        ("kreadconfig6", ["--version"]),
        ("kwriteconfig6", ["--version"]),
    ):
        bin_path = shutil.which(binary)
        if not bin_path:
            continue
        try:
            output = subprocess.check_output(
                [bin_path, *args],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
            ).strip()
            # kf6-config outputs "KDE Frameworks: 6.x.y", kreadconfig6 outputs "kreadconfig6 6.x.y"
            kf_match = re.search(r"KDE Frameworks:\s*(\d+\.\d+(?:\.\d+)?)", output)
            if kf_match:
                return kf_match.group(1)
            generic = re.search(r"(\d+\.\d+(?:\.\d+)?)", output)
            if generic:
                return generic.group(1)
        except Exception:
            continue

    # Fallback for Arch Linux (and derivatives) where kf6-config is not packaged
    # and kreadconfig6/kwriteconfig6 may not expose a parseable version.
    pacman_bin = shutil.which("pacman")
    if pacman_bin:
        for pkg in ("kcoreaddons", "kconfig", "kio", "kwidgetsaddons", "kxmlgui"):
            try:
                output = subprocess.check_output(
                    [pacman_bin, "-Q", pkg],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    timeout=2.0,
                ).strip()
                parts = output.split()
                if len(parts) < 2 or parts[0] != pkg:
                    continue
                # Extract upstream version from e.g. "6.33.0-1" or "1:6.33.0-1.1"
                ver_match = re.match(
                    r"^(?:\d+:)?(\d+\.\d+(?:\.\d+)?)(?:-[A-Za-z0-9_.]+)?$",
                    parts[1],
                )
                if ver_match:
                    return ver_match.group(1)
            except Exception:
                continue

    return "Unknown"


def detect_session_type() -> str:
    """Detect display session protocol ('wayland', 'x11', or 'tty') honestly from environment."""
    xdg_session = os.environ.get("XDG_SESSION_TYPE", "").strip().lower()
    if xdg_session in {"wayland", "x11", "tty"}:
        return xdg_session
    if os.environ.get("WAYLAND_DISPLAY"):
        return "wayland"
    if os.environ.get("DISPLAY"):
        return "x11"
    return "tty"


def detect_dbus_status() -> tuple[bool, bool]:
    """Check whether a D-Bus session bus exists and org.kde.plasmashell responds (read-only)."""
    dbus_addr = bool(os.environ.get("DBUS_SESSION_BUS_ADDRESS", "").strip())
    qdbus_bin = shutil.which("qdbus6") or shutil.which("qdbus")
    if not qdbus_bin:
        return dbus_addr, False

    try:
        res = subprocess.run(
            [qdbus_bin, "org.kde.plasmashell", "/PlasmaShell"],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        if res.returncode == 0:
            return True, True
        return dbus_addr, False
    except Exception:
        return dbus_addr, False


def detect_distribution() -> str:
    """Read distribution name from /etc/os-release safely."""
    os_release = Path("/etc/os-release")
    if os_release.is_file():
        try:
            with open(os_release, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("PRETTY_NAME="):
                        return line.split("=", 1)[1].strip('"\'')
                    if line.startswith("NAME=") and "distro" not in locals():
                        distro = line.split("=", 1)[1].strip('"\'')
            if "distro" in locals():
                return distro
        except Exception:
            pass
    return "Linux"


def read_kdeglobals_info(kdeglobals_path: Optional[Path] = None) -> tuple[str, str, str]:
    """Extract LookAndFeelPackage, font, and fixed font from kdeglobals without modifying it."""
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    default_root = Path(xdg_config) if xdg_config else (Path.home() / ".config")
    path = kdeglobals_path or (default_root / "kdeglobals")
    look_and_feel = "Breeze Dark (Default)"
    font = "System Default"
    fixed_font = "System Monospace"

    if path.is_file():
        try:
            cfg = configparser.ConfigParser(interpolation=None)
            cfg.optionxform = str  # preserve case
            cfg.read(path, encoding="utf-8")

            if cfg.has_section("KDE"):
                laf = cfg.get("KDE", "LookAndFeelPackage", fallback="")
                if laf:
                    look_and_feel = laf

            if cfg.has_section("General"):
                f_val = cfg.get("General", "font", fallback="")
                if f_val:
                    font = f_val.split(",")[0]
                fix_val = cfg.get("General", "fixed", fallback="")
                if fix_val:
                    fixed_font = fix_val.split(",")[0]
        except Exception:
            pass

    return look_and_feel, font, fixed_font


def get_system_info(kdeglobals_path: Optional[Path] = None) -> SystemInfo:
    """Gather all environment and KDE Plasma 6 details read-only."""
    try:
        from PySide6.QtCore import qVersion
        qt_ver = qVersion()
    except ImportError:
        qt_ver = "Not installed"
    except Exception:
        qt_ver = "Unknown"

    plasma_ver = detect_plasma_version()
    frameworks_ver = detect_frameworks_version()
    is_plasma_6 = plasma_ver.startswith("6.")

    session_type = detect_session_type()
    desktop_env = os.environ.get("XDG_CURRENT_DESKTOP", "").strip() or "Unknown"
    distro = detect_distribution()
    kernel_ver = platform.release()
    arch = platform.machine()

    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    config_root = (
        kdeglobals_path.parent
        if kdeglobals_path is not None
        else (Path(xdg_config) if xdg_config else (Path.home() / ".config"))
    )

    look_and_feel, font, fixed_font = read_kdeglobals_info(kdeglobals_path)

    tools = {
        "plasmashell": bool(shutil.which("plasmashell")),
        "plasma-apply-colorscheme": bool(shutil.which("plasma-apply-colorscheme")),
        "plasma-apply-lookandfeel": bool(shutil.which("plasma-apply-lookandfeel")),
        "kwriteconfig6": bool(shutil.which("kwriteconfig6")),
        "kreadconfig6": bool(shutil.which("kreadconfig6")),
        "qdbus6": bool(shutil.which("qdbus6")),
    }

    dbus_available, plasmashell_dbus_ready = detect_dbus_status()
    config_files_present = {
        fname: (config_root / fname).is_file() for fname in KDE_CONFIG_FILENAMES
    }

    return SystemInfo(
        plasma_version=plasma_ver,
        frameworks_version=frameworks_ver,
        qt_version=qt_ver,
        session_type=session_type,
        desktop_environment=desktop_env,
        distribution=distro,
        kernel_version=kernel_ver,
        architecture=arch,
        active_look_and_feel=look_and_feel,
        active_font=font,
        active_fixed_font=fixed_font,
        tools_available=tools,
        is_plasma_6=is_plasma_6,
        safe_mode_active=True,
        dbus_available=dbus_available,
        plasmashell_dbus_ready=plasmashell_dbus_ready,
        config_root=str(config_root),
        config_files_present=config_files_present,
    )


def check_live_mode_readiness(info: Optional[SystemInfo] = None) -> tuple[bool, List[str]]:
    """Run read-only preflight checks for enabling Live Mode.

    Returns (is_ready, blocking_reasons). Never modifies KDE state.
    """
    s = info or get_system_info()
    reasons: List[str] = []
    if s.qt_version in {"Not installed", "Unknown", ""}:
        reasons.append(f"PySide6/Qt GUI runtime: {s.qt_version or 'Not installed'} (GUI requires PySide6>=6.6.0).")
    if not s.is_plasma_6:
        reasons.append(f"KDE Plasma 6 not detected (found: {s.plasma_version}).")
    if s.session_type != "wayland":
        reasons.append(f"Wayland session required (detected: {s.session_type}).")
    missing = s.missing_tools()
    if missing:
        reasons.append(f"Missing utilities: {', '.join(missing)}")
    if not s.plasmashell_dbus_ready:
        reasons.append("PlasmaShell D-Bus interface is not reachable from this environment.")
    return (len(reasons) == 0), reasons


def format_diagnostics_report(info: Optional[SystemInfo] = None) -> str:
    """Format a human-readable, non-destructive KDE Plasma 6 preflight diagnostics report."""
    s = info or get_system_info()
    lines = [
        "PlasmaForge — Read-Only KDE Plasma 6 Environment Diagnostics",
        "============================================================",
        f"Distribution           : {s.distribution}",
        f"Kernel / Arch          : {s.kernel_version} ({s.architecture})",
        f"Desktop Environment    : {s.desktop_environment}",
        f"Session Protocol       : {s.session_type}",
        f"KDE Plasma Version     : {s.plasma_version} (Plasma 6 detected: {'yes' if s.is_plasma_6 else 'no'})",
        f"KDE Frameworks Version : {s.frameworks_version}",
        f"Qt Version (PySide6)   : {s.qt_version}",
        f"Active Look & Feel     : {s.active_look_and_feel}",
        f"D-Bus Session Bus      : {'available' if s.dbus_available else 'unavailable'}",
        f"PlasmaShell D-Bus      : {'ready' if s.plasmashell_dbus_ready else 'unavailable'}",
        "",
        "KDE Plasma 6 Utilities:",
    ]
    for tool_name, available in s.tools_available.items():
        status = "INSTALLED" if available else "MISSING"
        lines.append(f"  - {tool_name:<26} : {status}")

    lines.append("")
    lines.append(f"KDE Configuration Directory: {s.config_root}")
    for fname, present in s.config_files_present.items():
        status = "present" if present else "not found"
        lines.append(f"  - {fname:<42} : {status}")

    ready, reasons = check_live_mode_readiness(s)
    lines.append("")
    if ready:
        lines.append("Readiness: READY for Live Mode KDE Plasma 6 Wayland validation.")
    else:
        lines.append("Readiness: SAFE MODE ONLY on this host (live KDE Plasma 6 Wayland prerequisites incomplete).")
        for reason in reasons:
            lines.append(f"  {reason}")

    return "\n".join(lines)
