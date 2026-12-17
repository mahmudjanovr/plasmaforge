"""Safe inspection of KDE Plasma color schemes and desktop styles."""

from __future__ import annotations

import configparser
import json
import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List, Optional


def detect_active_color_scheme(kdeglobals_path: Optional[Path] = None) -> str:
    """Safely detect the currently active KDE color scheme."""
    # When an explicit path is provided (e.g. testing or custom root), treat it as
    # authoritative and never fall through to live host CLI tools or ~/.config.
    if kdeglobals_path is not None:
        if kdeglobals_path.is_file():
            try:
                cfg = configparser.ConfigParser(interpolation=None)
                cfg.optionxform = str
                cfg.read(kdeglobals_path, encoding="utf-8")
                if cfg.has_section("General"):
                    cs = cfg.get("General", "ColorScheme", fallback="").strip()
                    if cs:
                        return cs
                if cfg.has_section("KDE"):
                    laf = cfg.get("KDE", "LookAndFeelPackage", fallback="").strip()
                    if laf:
                        return laf
            except Exception:
                pass
        return ""

    # First priority for live desktop: ask plasma-apply-colorscheme -l if available
    bin_path = shutil.which("plasma-apply-colorscheme")
    if bin_path:
        try:
            res = subprocess.run(
                [bin_path, "-l"],
                capture_output=True,
                text=True,
                timeout=2.0,
            )
            for line in res.stdout.splitlines():
                if "(current color scheme)" in line:
                    match = re.search(r"\*\s+([A-Za-z0-9_.\-]+)", line)
                    if match:
                        return match.group(1).strip()
        except Exception:
            pass

    # Second priority: read ColorScheme via kreadconfig6
    kread = shutil.which("kreadconfig6")
    if kread:
        try:
            res = subprocess.run(
                [kread, "--file", "kdeglobals", "--group", "General", "--key", "ColorScheme"],
                capture_output=True,
                text=True,
                timeout=2.0,
            )
            val = res.stdout.strip()
            if val:
                return val
        except Exception:
            pass

    # Third priority: parse live ~/.config/kdeglobals directly
    path = kdeglobals_path or (Path.home() / ".config" / "kdeglobals")
    if path.is_file():
        try:
            cfg = configparser.ConfigParser(interpolation=None)
            cfg.optionxform = str
            cfg.read(path, encoding="utf-8")
            if cfg.has_section("General"):
                cs = cfg.get("General", "ColorScheme", fallback="")
                if cs:
                    return cs
            if cfg.has_section("KDE"):
                laf = cfg.get("KDE", "LookAndFeelPackage", fallback="")
                if laf:
                    return laf
        except Exception:
            pass

    return "BreezeDark"


def _rgb_to_hex(rgb_str: Optional[str], default: str = "#202328") -> str:
    """Convert KDE RGB string (e.g. '32,35,38') to Hex color (e.g. '#202326')."""
    if not rgb_str:
        return default
    parts = [p.strip() for p in rgb_str.split(",")]
    if len(parts) >= 3:
        try:
            r = max(0, min(255, int(parts[0])))
            g = max(0, min(255, int(parts[1])))
            b = max(0, min(255, int(parts[2])))
            return f"#{r:02x}{g:02x}{b:02x}"
        except ValueError:
            pass
    return default


@dataclass
class ColorSchemeInfo:
    """Metadata and palette preview for a KDE color scheme."""

    id: str
    name: str
    file_path: str
    is_user_scheme: bool
    window_bg: str
    window_fg: str
    view_bg: str
    view_fg: str
    selection_bg: str
    selection_fg: str
    button_bg: str
    button_fg: str
    is_active: bool = False

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


@dataclass
class PlasmaStyleInfo:
    """Metadata for a KDE Plasma desktop theme / style."""

    id: str
    name: str
    comment: str
    author: str
    path: str
    is_user_style: bool

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


class ThemeInspector:
    """Safe, read-only scanner for installed KDE color schemes and Plasma styles."""

    def __init__(self, kdeglobals_path: Optional[Path] = None) -> None:
        self.kdeglobals_path = kdeglobals_path
        xdg_data_home = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
        xdg_data_dirs_raw = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
        xdg_data_dirs = [Path(p) for p in xdg_data_dirs_raw.split(":") if p.strip()]

        s_dirs: List[Path] = [xdg_data_home / "color-schemes"]
        p_dirs: List[Path] = [xdg_data_home / "plasma" / "desktoptheme"]

        for d in xdg_data_dirs:
            sd = d / "color-schemes"
            if sd not in s_dirs:
                s_dirs.append(sd)
            pd = d / "plasma" / "desktoptheme"
            if pd not in p_dirs:
                p_dirs.append(pd)

        if Path("/usr/share/color-schemes") not in s_dirs:
            s_dirs.append(Path("/usr/share/color-schemes"))
        if Path("/usr/share/plasma/desktoptheme") not in p_dirs:
            p_dirs.append(Path("/usr/share/plasma/desktoptheme"))

        self.scheme_dirs = s_dirs
        self.plasma_dirs = p_dirs

    def get_active_scheme_id(self) -> str:
        """Return the ID of the currently active KDE color scheme."""
        return detect_active_color_scheme(self.kdeglobals_path)

    def get_color_schemes(self) -> List[ColorSchemeInfo]:
        """Discover and parse installed color schemes."""
        schemes: List[ColorSchemeInfo] = []
        seen_names = set()
        active_id = self.get_active_scheme_id()

        for directory in self.scheme_dirs:
            if not directory.is_dir():
                continue
            is_user = directory.resolve().is_relative_to(Path.home().resolve())

            for path in sorted(directory.glob("*.colors")):
                try:
                    cfg = configparser.ConfigParser(interpolation=None)
                    cfg.optionxform = str
                    cfg.read(path, encoding="utf-8")

                    name = path.stem
                    if cfg.has_section("General"):
                        name = cfg.get("General", "Name", fallback=path.stem)

                    if name in seen_names:
                        continue
                    seen_names.add(name)

                    win_bg = _rgb_to_hex(
                        cfg.get("Colors:Window", "BackgroundNormal", fallback=None),
                        "#202328",
                    )
                    win_fg = _rgb_to_hex(
                        cfg.get("Colors:Window", "ForegroundNormal", fallback=None),
                        "#f0f2f5",
                    )
                    view_bg = _rgb_to_hex(
                        cfg.get("Colors:View", "BackgroundNormal", fallback=None),
                        "#181a1f",
                    )
                    view_fg = _rgb_to_hex(
                        cfg.get("Colors:View", "ForegroundNormal", fallback=None),
                        "#f0f2f5",
                    )
                    sel_bg = _rgb_to_hex(
                        cfg.get("Colors:Selection", "BackgroundNormal", fallback=None),
                        "#14b8a6",
                    )
                    sel_fg = _rgb_to_hex(
                        cfg.get("Colors:Selection", "ForegroundNormal", fallback=None),
                        "#ffffff",
                    )
                    btn_bg = _rgb_to_hex(
                        cfg.get("Colors:Button", "BackgroundNormal", fallback=None),
                        "#2d3139",
                    )
                    btn_fg = _rgb_to_hex(
                        cfg.get("Colors:Button", "ForegroundNormal", fallback=None),
                        "#e0e2e6",
                    )

                    is_active = bool(
                        active_id
                        and (
                            path.stem == active_id
                            or name == active_id
                            or path.stem.lower() == active_id.lower()
                            or name.lower() == active_id.lower()
                        )
                    )

                    schemes.append(
                        ColorSchemeInfo(
                            id=path.stem,
                            name=name,
                            file_path=str(path),
                            is_user_scheme=is_user,
                            window_bg=win_bg,
                            window_fg=win_fg,
                            view_bg=view_bg,
                            view_fg=view_fg,
                            selection_bg=sel_bg,
                            selection_fg=sel_fg,
                            button_bg=btn_bg,
                            button_fg=btn_fg,
                            is_active=is_active,
                        )
                    )
                except Exception:
                    continue

        return schemes

    def get_plasma_styles(self) -> List[PlasmaStyleInfo]:
        """Discover installed Plasma desktop styles."""
        styles: List[PlasmaStyleInfo] = []
        seen_ids = set()

        for directory in self.plasma_dirs:
            if not directory.is_dir():
                continue
            is_user = directory.resolve().is_relative_to(Path.home().resolve())

            for sub in sorted(directory.iterdir()):
                if not sub.is_dir() or sub.name in seen_ids:
                    continue

                theme_id = sub.name
                name = theme_id.capitalize()
                comment = "Plasma Desktop Theme"
                author = "KDE Community"

                meta_json = sub / "metadata.json"
                if meta_json.is_file():
                    try:
                        with open(meta_json, "r", encoding="utf-8") as f:
                            data = json.load(f)
                            kplugin = data.get("KPlugin", {})
                            name = kplugin.get("Name", name)
                            comment = kplugin.get("Description", comment)
                            authors = kplugin.get("Authors", [])
                            if authors and isinstance(authors, list):
                                author = authors[0].get("Name", author)
                    except Exception:
                        pass
                else:
                    meta_desk = sub / "metadata.desktop"
                    if meta_desk.is_file():
                        try:
                            cfg = configparser.ConfigParser(interpolation=None)
                            cfg.optionxform = str
                            cfg.read(meta_desk, encoding="utf-8")
                            sec = (
                                "Desktop Entry"
                                if cfg.has_section("Desktop Entry")
                                else cfg.sections()[0]
                            )
                            name = cfg.get(sec, "Name", fallback=name)
                            comment = cfg.get(sec, "Comment", fallback=comment)
                            author = cfg.get(
                                sec, "X-KDE-PluginInfo-Author", fallback=author
                            )
                        except Exception:
                            pass

                seen_ids.add(theme_id)
                styles.append(
                    PlasmaStyleInfo(
                        id=theme_id,
                        name=name,
                        comment=comment,
                        author=author,
                        path=str(sub),
                        is_user_style=is_user,
                    )
                )

        return styles
