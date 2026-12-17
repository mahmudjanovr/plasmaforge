"""Safe, verified KDE Plasma 6 Global Theme (Look and Feel) application engine.

Guarantees:
1. Strict theme identifier validation.
2. Structured diff / impact preview of affected KDE configuration components.
3. Pre-apply cryptographic snapshot of all affected KDE configuration files.
4. Safe Mode simulation enforcement (zero live writes when Safe Mode is active).
5. Non-shell argument vector execution of 'plasma-apply-lookandfeel -a'.
6. Post-apply verification of configuration state.
7. Automated rollback on execution or verification failure.
8. Component limitation reporting for themes referencing missing third-party dependencies.
"""

from __future__ import annotations

import configparser
import difflib
import io
import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from plasmaforge.core.backup_manager import BackupManager
from plasmaforge.core.theme_installer import (
    InstalledThemeInfo,
    ThemeInstallationError,
    ThemePackageInspector,
)
from plasmaforge.core.transaction import (
    ApplyOperation,
    TransactionalSafetyEngine,
    TransactionResult,
    TransactionState,
)

SAFE_THEME_ID_REGEX = re.compile(r"^[a-zA-Z0-9_.\-]+$")


@dataclass
class ThemeDependency:
    """Structured dependency status for a Global Theme component."""

    component: str
    name: str
    requirement: str  # "required" or "optional"
    installed: bool
    fallback_note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class GlobalThemeApplyResult:
    """Result of a Global Theme application operation."""

    success: bool
    message: str
    theme_id: str
    backup_id: str = ""
    rolled_back: bool = False
    is_dry_run: bool = False
    diff_preview: str = ""
    affected_components: Dict[str, str] = None  # type: ignore[assignment]
    unsupported_warnings: List[str] = None  # type: ignore[assignment]
    dependencies: List[Dict[str, Any]] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.affected_components is None:
            self.affected_components = {}
        if self.unsupported_warnings is None:
            self.unsupported_warnings = []
        if self.dependencies is None:
            self.dependencies = []


class GlobalThemeApplier:
    """Coordinates safe inspection, diff preview, backup, apply, and rollback for Global Themes."""

    def __init__(
        self,
        backup_manager: Optional[BackupManager] = None,
        safe_mode: bool = True,
        source_config_dir: Optional[Path] = None,
        tool_binary: Optional[str] = None,
        inspector: Optional[ThemePackageInspector] = None,
    ) -> None:
        self.backup_manager = backup_manager or BackupManager()
        self.safe_mode = safe_mode
        self.source_config_dir = source_config_dir or (Path.home() / ".config")
        self.tool_binary = (
            tool_binary
            if tool_binary is not None
            else shutil.which("plasma-apply-lookandfeel")
        )
        self.inspector = inspector or ThemePackageInspector()
        self.safety_engine = TransactionalSafetyEngine(
            backup_manager=self.backup_manager,
            safe_mode=self.safe_mode,
            source_config_dir=self.source_config_dir,
        )

    def _xdg_data_roots(self) -> List[Path]:
        """Return ordered XDG data roots for read-only asset discovery."""
        xdg_data_home = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
        xdg_data_dirs_raw = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
        roots: List[Path] = [xdg_data_home]
        for raw in xdg_data_dirs_raw.split(":"):
            if raw.strip():
                p = Path(raw.strip())
                if p not in roots:
                    roots.append(p)
        usr_share = Path("/usr/share")
        if usr_share not in roots:
            roots.append(usr_share)
        return roots

    def find_theme(self, theme_id: str) -> Optional[InstalledThemeInfo]:
        """Locate an installed theme by ID or directory name."""
        if not theme_id or not SAFE_THEME_ID_REGEX.match(theme_id.strip()):
            return None

        clean_id = theme_id.strip().lower()
        for installed in self.inspector.list_installed_themes():
            if installed.id.lower() == clean_id or Path(installed.path).name.lower() == clean_id:
                return installed
        return None

    def detect_active_theme_id(self) -> str:
        """Detect the active Global Theme from kdeglobals or plasma-apply-lookandfeel -l."""
        # 1. Try reading ~/.config/kdeglobals [KDE] LookAndFeelPackage
        kdeglobals = self.source_config_dir / "kdeglobals"
        if kdeglobals.is_file():
            try:
                cfg = configparser.ConfigParser(interpolation=None)
                cfg.optionxform = str
                cfg.read(kdeglobals, encoding="utf-8")
                if cfg.has_section("KDE") and cfg.has_option("KDE", "LookAndFeelPackage"):
                    val = cfg.get("KDE", "LookAndFeelPackage", fallback="").strip()
                    if val:
                        return val
            except Exception:
                pass

        # 2. Try asking kreadconfig6
        kread = shutil.which("kreadconfig6")
        if kread:
            try:
                res = subprocess.run(
                    [kread, "--file", "kdeglobals", "--group", "KDE", "--key", "LookAndFeelPackage"],
                    capture_output=True,
                    text=True,
                    timeout=2.0,
                )
                val = res.stdout.strip()
                if val:
                    return val
            except Exception:
                pass

        return "org.kde.breeze.desktop"

    def inspect_theme_dependencies(self, theme_info: InstalledThemeInfo) -> List[ThemeDependency]:
        """Inspect required and optional dependencies referenced by a Global Theme.

        PlasmaForge never silently installs third-party icon, cursor, or style packages.
        """
        deps: List[ThemeDependency] = []
        pkg_path = Path(theme_info.path)
        pkg_valid = pkg_path.is_dir() and (
            (pkg_path / "metadata.json").is_file() or (pkg_path / "metadata.desktop").is_file()
        )
        deps.append(
            ThemeDependency(
                component="Look & Feel Package",
                name=theme_info.id,
                requirement="required",
                installed=pkg_valid,
                fallback_note=(
                    "Installed Look & Feel package is ready."
                    if pkg_valid
                    else "Required Global Theme package files are missing and cannot be applied."
                ),
            )
        )

        components = dict(theme_info.components)

        if "Color Scheme" in components and components["Color Scheme"]:
            cs_name = components["Color Scheme"]
            cs_present = self._is_color_scheme_present(cs_name, pkg_path)
            deps.append(
                ThemeDependency(
                    component="Color Scheme",
                    name=cs_name,
                    requirement="optional",
                    installed=cs_present,
                    fallback_note=(
                        "Color scheme is installed."
                        if cs_present
                        else f"Optional color scheme '{cs_name}' is not installed; KDE Plasma will keep the current palette unless installed separately."
                    ),
                )
            )

        if "Plasma Desktop Theme" in components and components["Plasma Desktop Theme"]:
            dt_name = components["Plasma Desktop Theme"]
            dt_present = self._is_plasma_style_present(dt_name)
            deps.append(
                ThemeDependency(
                    component="Plasma Desktop Theme",
                    name=dt_name,
                    requirement="optional",
                    installed=dt_present,
                    fallback_note=(
                        "Plasma desktop style is installed."
                        if dt_present
                        else f"Optional Plasma style '{dt_name}' is not installed; KDE Plasma will fall back to the default shell theme."
                    ),
                )
            )

        if "Icon Theme" in components and components["Icon Theme"]:
            ic_name = components["Icon Theme"]
            ic_present = self._is_icon_theme_present(ic_name)
            deps.append(
                ThemeDependency(
                    component="Icon Theme",
                    name=ic_name,
                    requirement="optional",
                    installed=ic_present,
                    fallback_note=(
                        "Icon theme is installed."
                        if ic_present
                        else f"Optional third-party icon theme '{ic_name}' is not installed. PlasmaForge will not silently install external themes; KDE Plasma will fall back to default icons."
                    ),
                )
            )

        if "Cursor Theme" in components and components["Cursor Theme"]:
            cur_name = components["Cursor Theme"]
            cur_present = self._is_cursor_theme_present(cur_name)
            deps.append(
                ThemeDependency(
                    component="Cursor Theme",
                    name=cur_name,
                    requirement="optional",
                    installed=cur_present,
                    fallback_note=(
                        "Cursor theme is installed."
                        if cur_present
                        else f"Optional third-party cursor theme '{cur_name}' is not installed. PlasmaForge will not silently install external themes; KDE Plasma will fall back to default cursors."
                    ),
                )
            )

        if "Window Decoration" in components and components["Window Decoration"]:
            wd_name = components["Window Decoration"]
            wd_present = self._is_window_decoration_present(wd_name)
            deps.append(
                ThemeDependency(
                    component="Window Decoration",
                    name=wd_name,
                    requirement="optional",
                    installed=wd_present,
                    fallback_note=(
                        "Window decoration theme is installed."
                        if wd_present
                        else f"Optional window decoration '{wd_name}' is not installed; KWin will fall back to Breeze window decorations."
                    ),
                )
            )

        return deps

    def analyze_theme_impact(self, theme_info: InstalledThemeInfo) -> Tuple[Dict[str, str], List[str], List[str]]:
        """Analyze what configuration files and components the theme will modify.

        Returns:
            affected_components: mapping of component name -> value
            affected_files: list of configuration filenames that may be modified
            warnings: list of notes/warnings about unverified external dependencies
        """
        affected_components: Dict[str, str] = dict(theme_info.components)
        affected_files_set: Set[str] = {"kdeglobals", "plasmarc"}
        warnings: List[str] = []

        defaults_path = Path(theme_info.path) / "contents" / "defaults"
        if defaults_path.is_file():
            try:
                cfg = configparser.ConfigParser(interpolation=None)
                cfg.optionxform = str
                cfg.read(defaults_path, encoding="utf-8")

                for sec in cfg.sections():
                    if sec.startswith("kdeglobals"):
                        affected_files_set.add("kdeglobals")
                    elif sec.startswith("plasmarc"):
                        affected_files_set.add("plasmarc")
                    elif sec.startswith("kwinrc"):
                        affected_files_set.add("kwinrc")
                    elif sec.startswith("kcminputrc"):
                        affected_files_set.add("kcminputrc")
                    elif sec.startswith("plasma-org.kde.plasma.desktop-appletsrc"):
                        affected_files_set.add("plasma-org.kde.plasma.desktop-appletsrc")
            except Exception:
                pass

        for dep in self.inspect_theme_dependencies(theme_info):
            if not dep.installed:
                tag = "[Required]" if dep.requirement == "required" else "[Optional]"
                warnings.append(f"{tag} {dep.fallback_note}")

        # At minimum, kdeglobals and plasmarc are always touched by Look and Feel packages
        affected_files = sorted(list(affected_files_set))
        return affected_components, affected_files, warnings

    def _is_color_scheme_present(self, scheme_name: str, pkg_path: Optional[Path] = None) -> bool:
        """Check if a color scheme file exists in XDG color-schemes paths or bundled in package."""
        if not scheme_name:
            return True
        clean = scheme_name.strip().lower()
        if pkg_path and (pkg_path / "contents" / "colors").is_dir():
            if any(p.stem.lower() == clean for p in (pkg_path / "contents" / "colors").glob("*.colors")):
                return True
        for root in self._xdg_data_roots():
            cs_dir = root / "color-schemes"
            if not cs_dir.is_dir():
                continue
            if (cs_dir / f"{scheme_name}.colors").is_file():
                return True
            if any(p.stem.lower() == clean for p in cs_dir.glob("*.colors")):
                return True
        return False

    def _is_plasma_style_present(self, style_name: str) -> bool:
        """Check if a Plasma desktop theme exists in XDG plasma/desktoptheme directories."""
        if not style_name or style_name.strip().lower() == "default":
            return True
        for root in self._xdg_data_roots():
            if (root / "plasma" / "desktoptheme" / style_name).is_dir():
                return True
        return False

    def _is_window_decoration_present(self, decoration_name: str) -> bool:
        """Check if a KWin Aurorae decoration theme exists; built-in Breeze/Plastik are treated as present."""
        if not decoration_name:
            return True
        clean = decoration_name.strip()
        lower = clean.lower()
        if lower in ("breeze", "org.kde.breeze", "org.kde.kwin.aurorae", "plastik", "kwin4_decoration_qml_plastik"):
            return True
        aurorae_name = clean
        if aurorae_name.startswith("__aurorae__svg__"):
            aurorae_name = aurorae_name[len("__aurorae__svg__"):]
        for root in self._xdg_data_roots():
            if (root / "aurorae" / "themes" / aurorae_name).is_dir():
                return True
        return False

    def _is_icon_theme_present(self, theme_name: str) -> bool:
        """Check if an icon theme directory exists in XDG user or system icons directories."""
        if not theme_name:
            return True
        candidates = [root / "icons" / theme_name for root in self._xdg_data_roots()]
        candidates.append(Path.home() / ".icons" / theme_name)
        return any(c.is_dir() for c in candidates)

    def _is_cursor_theme_present(self, theme_name: str) -> bool:
        """Check if a cursor theme directory exists in XDG icons or ~/.icons directories."""
        if not theme_name:
            return True
        candidates = [root / "icons" / theme_name for root in self._xdg_data_roots()]
        candidates.append(Path.home() / ".icons" / theme_name)
        return any(c.is_dir() for c in candidates)

    def generate_diff_preview(self, theme_info: InstalledThemeInfo) -> str:
        """Generate a structured unified diff preview showing what settings will be applied."""
        lines: List[str] = [
            f"# Global Theme Application Preview: {theme_info.name} ({theme_info.id})",
            f"# Package Path: {theme_info.path}",
            f"# Version: {theme_info.version} | Author: {theme_info.author}",
            "--------------------------------------------------\n",
        ]

        defaults_path = Path(theme_info.path) / "contents" / "defaults"
        if not defaults_path.is_file():
            lines.append(f"Target look and feel package will be set to '{theme_info.id}' in ~/.config/kdeglobals.")
            return "\n".join(lines)

        try:
            defaults_text = defaults_path.read_text(encoding="utf-8", errors="replace")
            lines.append("# Intended Configuration Defaults (contents/defaults):\n")
            lines.append(defaults_text.strip())
            lines.append("\n\n# Target Configuration Updates:")
            lines.append(f"~/.config/kdeglobals: [KDE] LookAndFeelPackage = {theme_info.id}")
            for comp_name, comp_val in theme_info.components.items():
                lines.append(f"  • {comp_name} => {comp_val}")
        except Exception as e:
            lines.append(f"Error computing diff preview: {e}")

        return "\n".join(lines)

    def _execute_apply_command(self, theme_id: str) -> subprocess.CompletedProcess:
        """Execute plasma-apply-lookandfeel without shell expansion."""
        if not self.tool_binary or not Path(self.tool_binary).is_file():
            raise ThemeInstallationError("KDE utility 'plasma-apply-lookandfeel' is not available.")

        return subprocess.run(
            [self.tool_binary, "-a", theme_id],
            capture_output=True,
            text=True,
            timeout=12.0,
        )

    def apply_theme(
        self,
        theme_id: str,
        force_safe_mode: Optional[bool] = None,
    ) -> GlobalThemeApplyResult:
        """Apply Global Theme with pre-apply backup, execution, verification, and rollback."""
        if force_safe_mode is False and self.safe_mode:
            return GlobalThemeApplyResult(
                success=False,
                message="Safety violation: force_safe_mode=False cannot bypass active Safe Mode.",
                theme_id=theme_id,
                is_dry_run=False,
            )
        is_safe = self.safe_mode or (force_safe_mode is True)

        # 1. Locate and validate theme
        theme = self.find_theme(theme_id)
        if not theme:
            return GlobalThemeApplyResult(
                success=False,
                message=f"Global Theme '{theme_id}' was not found in installed Look and Feel paths.",
                theme_id=theme_id,
            )

        # 2. Analyze impact and generate preview
        components, affected_files, warnings = self.analyze_theme_impact(theme)
        dependencies = [dep.to_dict() for dep in self.inspect_theme_dependencies(theme)]
        diff_text = self.generate_diff_preview(theme)

        # 3. Check if already active
        current_active = self.detect_active_theme_id()
        if (
            current_active
            and (current_active.lower() == theme.id.lower() or current_active.lower() == theme.name.lower())
        ):
            return GlobalThemeApplyResult(
                success=True,
                message=f"Global Theme '{theme.name}' is already active.",
                theme_id=theme.id,
                diff_preview=diff_text,
                is_dry_run=is_safe,
                affected_components=components,
                unsupported_warnings=warnings,
                dependencies=dependencies,
            )

        # 3b. In Live Mode, require plasma-apply-lookandfeel before creating snapshots
        if not is_safe and not self.tool_binary:
            return GlobalThemeApplyResult(
                success=False,
                message="KDE utility 'plasma-apply-lookandfeel' is not installed or accessible on this system.",
                theme_id=theme.id,
                diff_preview=diff_text,
                is_dry_run=False,
                affected_components=components,
                unsupported_warnings=warnings,
                dependencies=dependencies,
            )

        # 4. Define apply and verify steps
        def apply_step() -> Tuple[bool, str]:
            try:
                proc = self._execute_apply_command(theme.id)
            except subprocess.TimeoutExpired:
                return False, "plasma-apply-lookandfeel timed out after 12 seconds."
            except Exception as e:
                return False, f"Failed to execute plasma-apply-lookandfeel: {e}"

            if proc.returncode != 0:
                err = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
                return False, f"plasma-apply-lookandfeel failed ({err})"

            return True, "Executed"

        def verify_step() -> Tuple[bool, str]:
            kdeglobals = self.source_config_dir / "kdeglobals"
            if not kdeglobals.is_file():
                return False, "Configuration file kdeglobals missing after applying theme."

            # Strictly verify LookAndFeelPackage matches the target theme
            try:
                cfg = configparser.ConfigParser(interpolation=None)
                cfg.optionxform = str
                cfg.read(kdeglobals, encoding="utf-8")
                if cfg.has_section("KDE"):
                    val: Optional[str] = None
                    for k, v in cfg.items("KDE"):
                        if k.lower() == "lookandfeelpackage":
                            val = v.strip()
                            break
                    if val is not None:
                        if val.lower() == theme.id.lower() or val.lower() == theme.name.lower():
                            return True, f"Verified: LookAndFeelPackage is '{val}'"
                        return (
                            False,
                            f"Verification failed: kdeglobals LookAndFeelPackage is '{val}', expected '{theme.id}'.",
                        )
                return (
                    False,
                    "Verification failed: [KDE] LookAndFeelPackage option missing in kdeglobals.",
                )
            except Exception as e:
                return False, f"Verification failed parsing configuration: {e}"

        operation = ApplyOperation(
            id=f"apply_global_theme_{theme.id}",
            title=f"Apply Global Theme '{theme.name}'",
            description=f"Applies Global Theme '{theme.name}' ({theme.id}) using plasma-apply-lookandfeel",
            affected_files=affected_files,
            diff_preview=diff_text,
            validate_fn=lambda: (True, "Valid"),
            apply_fn=apply_step,
            verify_fn=verify_step,
        )

        # 5. Execute transactionally
        self.safety_engine.safe_mode = self.safe_mode
        self.safety_engine.source_config_dir = self.source_config_dir
        tx_result: TransactionResult = self.safety_engine.execute(
            operation,
            confirmed=True,
            force_safe_mode=force_safe_mode,
        )

        return GlobalThemeApplyResult(
            success=tx_result.success,
            message=tx_result.message,
            theme_id=theme.id,
            backup_id=tx_result.backup_id,
            rolled_back=tx_result.rolled_back,
            is_dry_run=tx_result.is_dry_run,
            diff_preview=diff_text,
            affected_components=components,
            unsupported_warnings=warnings,
            dependencies=dependencies,
        )

    def restore_backup(
        self,
        backup_id: str,
        target_theme_id: Optional[str] = None,
        confirmed: bool = False,
        force_safe_mode: Optional[bool] = None,
    ) -> Tuple[bool, str]:
        """Restore configuration from a pre-apply snapshot transactionally.

        Restore Safety Policy:
        - In Safe Mode (unless explicitly overridden via force_safe_mode=False),
          this performs a non-destructive simulation and never writes KDE configs
          or invokes plasma-apply-lookandfeel.
        - In Live Mode, confirmed=True is required and a pre-restore safety
          snapshot is created automatically before writing.
        """
        self.safety_engine.safe_mode = self.safe_mode
        self.safety_engine.source_config_dir = self.source_config_dir

        tx_result = self.safety_engine.restore_snapshot_transactionally(
            snap_id=backup_id,
            confirmed=confirmed,
            force_safe_mode=force_safe_mode,
        )

        if not tx_result.success:
            return False, f"Failed to restore backup '{backup_id}': {tx_result.message}"

        if tx_result.is_dry_run:
            return True, tx_result.message

        # If previous theme ID is known, re-run tool to notify running apps
        if target_theme_id and self.tool_binary and Path(self.tool_binary).is_file():
            try:
                self._execute_apply_command(target_theme_id)
            except Exception:
                pass

        return True, f"Successfully restored configuration from backup '{backup_id}'."
