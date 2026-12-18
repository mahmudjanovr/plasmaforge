"""Reusable layout preset model and manager for PlasmaForge Desktop Builder.

Supports versioned JSON serialization, atomic file operations, validation,
and widget dependency verification for desktop layout presets.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import re
import stat
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from plasmaforge.core.desktop_layout import DesktopLayout, PanelConfig
from plasmaforge.core.safe_fs import (
    SafeFilesystemError,
    _lstat_if_exists,
    atomic_write_json_dir_fd,
    ensure_validated_directory,
    open_validated_directory_fd,
    read_regular_file_dir_fd,
    validate_directory_chain,
)

logger = logging.getLogger(__name__)

PRESET_SCHEMA_VERSION = 1
SAFE_PRESET_ID_PATTERN = re.compile(r"\A[A-Za-z0-9_\-]{1,128}\Z")


def is_valid_preset_id(preset_id: str) -> bool:
    """Validate a layout preset ID against a strict allowlist.

    Rejects empty strings, '.', '..', dots, path separators, null bytes, and whitespace.
    """
    if not isinstance(preset_id, str) or not preset_id:
        return False
    if preset_id in (".", "..") or "." in preset_id:
        return False
    if "/" in preset_id or "\\" in preset_id or "\x00" in preset_id:
        return False
    if any(ch.isspace() for ch in preset_id):
        return False
    return bool(SAFE_PRESET_ID_PATTERN.match(preset_id))


def _validate_directory_chain(
    raw_dir: Path, must_exist: bool = False, label: str = "preset storage directory"
) -> Tuple[bool, Optional[Path], str]:
    """Validate every path component from a trusted root down to raw_dir using O_DIRECTORY|O_NOFOLLOW."""
    return validate_directory_chain(raw_dir, must_exist=must_exist, label=label)


def _ensure_validated_directory(
    raw_dir: Path, label: str = "preset storage directory"
) -> Tuple[bool, Optional[Path], str]:
    """Validate every component from a trusted root and create missing components via pinned dir_fd."""
    return ensure_validated_directory(raw_dir, mode=0o755, label=label)


@dataclass
class LayoutPreset:
    """Versioned desktop layout preset specification."""

    id: str
    name: str
    description: str
    author: str = "User"
    created_at: str = ""
    schema_version: int = PRESET_SCHEMA_VERSION
    top_panel: PanelConfig = field(default_factory=lambda: PanelConfig(position="top", thickness=32))
    dock: PanelConfig = field(default_factory=lambda: PanelConfig(position="bottom", thickness=48, is_dock=True))
    desktop_widgets: List[str] = field(default_factory=list)
    show_widgets: bool = False
    required_widgets: List[str] = field(default_factory=list)
    compatibility_warnings: List[str] = field(default_factory=list)
    is_builtin: bool = False

    def __post_init__(self) -> None:
        if not self.created_at:
            self.created_at = datetime.datetime.now().astimezone().isoformat()
        # Collect required widgets automatically if not provided
        if not self.required_widgets:
            reqs: Set[str] = set()
            for applet in self.top_panel.applets:
                clean = self._normalize_plugin_id(applet)
                if clean:
                    reqs.add(clean)
            for applet in self.dock.applets:
                clean = self._normalize_plugin_id(applet)
                if clean:
                    reqs.add(clean)
            for widget in self.desktop_widgets:
                clean = self._normalize_plugin_id(widget)
                if clean:
                    reqs.add(clean)
            self.required_widgets = sorted(reqs)

    @staticmethod
    def _normalize_plugin_id(name: str) -> str:
        name = name.strip()
        if not name:
            return ""
        if not name.startswith("org.kde.") and not name.startswith("com."):
            return f"org.kde.plasma.{name}"
        return name

    def validate(self) -> List[str]:
        """Validate preset schema, bounds, and parameters."""
        errors: List[str] = []
        if not is_valid_preset_id(self.id):
            errors.append(f"Invalid preset ID '{self.id}'. Only alphanumeric characters, dashes, and underscores allowed.")
        if not self.name.strip():
            errors.append("Preset name cannot be empty.")
        if self.schema_version != PRESET_SCHEMA_VERSION:
            errors.append(f"Unsupported schema version {self.schema_version}. Expected {PRESET_SCHEMA_VERSION}.")

        errors.extend([f"Top panel: {e}" for e in self.top_panel.validate()])
        errors.extend([f"Dock: {e}" for e in self.dock.validate()])
        return errors

    def to_desktop_layout(self) -> DesktopLayout:
        """Convert preset into an editable workbench draft DesktopLayout."""
        return DesktopLayout(
            id=self.id,
            name=self.name,
            description=self.description,
            top_panel=PanelConfig.from_dict(self.top_panel.to_dict()),
            dock=PanelConfig.from_dict(self.dock.to_dict()),
            desktop_widgets=list(self.desktop_widgets),
            show_widgets=self.show_widgets or len(self.desktop_widgets) > 0,
            is_detected=False,
            is_preset=True,
        )

    @classmethod
    def from_desktop_layout(
        cls,
        layout: DesktopLayout,
        preset_id: str,
        name: str,
        description: str = "",
        author: str = "User",
    ) -> LayoutPreset:
        """Create a LayoutPreset from a DesktopLayout instance."""
        req_widgets = list(layout.top_panel.applets) + list(layout.dock.applets)
        return cls(
            schema_version=PRESET_SCHEMA_VERSION,
            id=preset_id,
            name=name,
            description=description,
            author=author,
            top_panel=PanelConfig.from_dict(layout.top_panel.to_dict()),
            dock=PanelConfig.from_dict(layout.dock.to_dict()),
            desktop_widgets=list(layout.desktop_widgets),
            show_widgets=layout.show_widgets or len(layout.desktop_widgets) > 0,
            required_widgets=sorted(list(set(req_widgets))),
            is_builtin=False,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "author": self.author,
            "created_at": self.created_at,
            "top_panel": self.top_panel.to_dict(),
            "dock": self.dock.to_dict(),
            "desktop_widgets": list(self.desktop_widgets),
            "show_widgets": self.show_widgets,
            "required_widgets": list(self.required_widgets),
            "compatibility_warnings": list(self.compatibility_warnings),
            "is_builtin": self.is_builtin,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> LayoutPreset:
        return cls(
            schema_version=int(data.get("schema_version", PRESET_SCHEMA_VERSION)),
            id=str(data.get("id", "custom")),
            name=str(data.get("name", "Custom Preset")),
            description=str(data.get("description", "")),
            author=str(data.get("author", "User")),
            created_at=str(data.get("created_at", "")),
            top_panel=PanelConfig.from_dict(data.get("top_panel", {})),
            dock=PanelConfig.from_dict(data.get("dock", {})),
            desktop_widgets=[str(w) for w in data.get("desktop_widgets", [])],
            show_widgets=bool(data.get("show_widgets", False)),
            required_widgets=[str(r) for r in data.get("required_widgets", [])],
            compatibility_warnings=[str(c) for c in data.get("compatibility_warnings", [])],
            is_builtin=bool(data.get("is_builtin", False)),
        )


def get_curated_layout_presets() -> List[LayoutPreset]:
    """Curated built-in layout presets."""
    return [
        LayoutPreset(
            id="classic_kde",
            name="Classic KDE",
            description="Conventional full-width bottom panel containing app launcher, task manager, and system tray.",
            author="KDE Community",
            top_panel=PanelConfig(
                position="none",
                thickness=32,
                visibility="always_visible",
                applets=[],
            ),
            dock=PanelConfig(
                position="bottom",
                thickness=44,
                visibility="always_visible",
                is_dock=False,
                icon_size=36,
                applets=["org.kde.plasma.kickoff", "org.kde.plasma.taskmanager", "org.kde.plasma.systemtray", "org.kde.plasma.digitalclock"],
            ),
            show_widgets=False,
            required_widgets=["org.kde.plasma.kickoff", "org.kde.plasma.taskmanager", "org.kde.plasma.systemtray", "org.kde.plasma.digitalclock"],
            compatibility_warnings=[],
            is_builtin=True,
        ),
        LayoutPreset(
            id="nothing_inspired",
            name="Nothing-Inspired",
            description="Minimalist dual arrangement: sleek top status bar and centered floating bottom dock with Nothing widgets.",
            author="PlasmaForge",
            top_panel=PanelConfig(
                position="top",
                thickness=32,
                visibility="always_visible",
                applets=["org.kde.plasma.kickoff", "org.kde.plasma.appmenu", "org.kde.plasma.digitalclock", "org.kde.plasma.systemtray"],
            ),
            dock=PanelConfig(
                position="bottom",
                thickness=52,
                visibility="dodge_windows",
                is_dock=True,
                icon_size=44,
                applets=["org.kde.plasma.icontasks"],
            ),
            desktop_widgets=["com.github.prayag2.modernclock"],
            show_widgets=True,
            required_widgets=["org.kde.plasma.kickoff", "org.kde.plasma.digitalclock", "org.kde.plasma.systemtray", "org.kde.plasma.icontasks"],
            compatibility_warnings=["Freeform desktop widget placement coordinates are simulated in builder preview."],
            is_builtin=True,
        ),
        LayoutPreset(
            id="clean_minimal",
            name="Clean Minimal",
            description="Distraction-free auto-hiding layout maximizing active workspace real estate.",
            author="PlasmaForge",
            top_panel=PanelConfig(
                position="top",
                thickness=30,
                visibility="auto_hide",
                applets=["org.kde.plasma.systemtray", "org.kde.plasma.digitalclock"],
            ),
            dock=PanelConfig(
                position="bottom",
                thickness=46,
                visibility="auto_hide",
                is_dock=True,
                icon_size=38,
                applets=["org.kde.plasma.icontasks"],
            ),
            show_widgets=False,
            required_widgets=["org.kde.plasma.systemtray", "org.kde.plasma.digitalclock", "org.kde.plasma.icontasks"],
            compatibility_warnings=[],
            is_builtin=True,
        ),
        LayoutPreset(
            id="dual_status_dock",
            name="Dual Status & Dock",
            description="Full-width top panel with system telemetry and launchers; floating bottom app launcher dock.",
            author="PlasmaForge",
            top_panel=PanelConfig(
                position="top",
                thickness=34,
                visibility="always_visible",
                applets=["org.kde.plasma.kickoff", "org.kde.plasma.panelspacer", "org.kde.plasma.digitalclock", "org.kde.plasma.panelspacer", "org.kde.plasma.systemmonitor", "org.kde.plasma.systemtray"],
            ),
            dock=PanelConfig(
                position="bottom",
                thickness=54,
                visibility="dodge_windows",
                is_dock=True,
                icon_size=44,
                applets=["org.kde.plasma.icontasks", "org.kde.plasma.mediacontroller", "org.kde.plasma.trash"],
            ),
            show_widgets=False,
            required_widgets=["org.kde.plasma.kickoff", "org.kde.plasma.digitalclock", "org.kde.plasma.systemtray", "org.kde.plasma.icontasks"],
            compatibility_warnings=[],
            is_builtin=True,
        ),
    ]


class LayoutPresetManager:
    """Manages saving, loading, importing, exporting, and validation of desktop layout presets."""

    def __init__(self, storage_dir: Optional[Path] = None) -> None:
        self.storage_dir = Path(storage_dir) if storage_dir is not None else (
            Path.home() / ".local" / "share" / "plasmaforge" / "layout_presets"
        )
        # Do not eagerly mkdir() in __init__ so symlinked ancestors can never be created or traversed.

    def _validate_storage_dir(self, must_exist: bool = False) -> Tuple[bool, Optional[Path], str]:
        """Verify every component of preset storage directory from a trusted base has no symlinks."""
        return _validate_directory_chain(
            self.storage_dir, must_exist=must_exist, label="preset storage directory"
        )

    def _resolve_preset_file(
        self, preset_id: str, must_exist: bool = False
    ) -> Tuple[bool, Optional[Path], str]:
        """Validate preset_id and verify target file is an immediate non-symlink child of storage_dir."""
        if not is_valid_preset_id(preset_id):
            return (
                False,
                None,
                f"Security check failed: invalid preset identifier '{preset_id}'.",
            )

        ok_root, resolved_root, root_err = self._validate_storage_dir(must_exist=must_exist)
        if not ok_root or resolved_root is None:
            return False, None, root_err

        expected_name = f"{preset_id}.json"
        target_file = self.storage_dir / expected_name
        target_st = _lstat_if_exists(target_file)
        if target_st is not None:
            if stat.S_ISLNK(target_st.st_mode):
                return (
                    False,
                    None,
                    f"Security violation: preset file '{target_file}' is a symbolic link.",
                )
            if not stat.S_ISREG(target_st.st_mode):
                return (
                    False,
                    None,
                    f"Security violation: preset path '{target_file}' is not a regular file.",
                )
        elif must_exist:
            return False, None, f"Preset '{preset_id}' not found."

        try:
            resolved_target = target_file.resolve()
        except OSError as e:
            return False, None, f"Failed to resolve preset path: {e}"

        if (
            resolved_target == resolved_root
            or resolved_target.parent != resolved_root
            or resolved_target.name != expected_name
            or not resolved_target.is_relative_to(resolved_root)
        ):
            return (
                False,
                None,
                f"Security violation: preset path for '{preset_id}' escapes '{self.storage_dir}'.",
            )

        return True, target_file, ""

    def list_presets(self) -> List[LayoutPreset]:
        """List all available presets (built-in curated presets + validated user saved presets)."""
        presets: Dict[str, LayoutPreset] = {}

        # 1. Built-in presets
        builtin_ids: Set[str] = set()
        for p in get_curated_layout_presets():
            presets[p.id] = p
            builtin_ids.add(p.id)

        # 2. User presets from a single pinned storage directory descriptor
        try:
            dir_fd = open_validated_directory_fd(
                self.storage_dir, create=False, label="preset storage directory"
            )
        except (FileNotFoundError, SafeFilesystemError, OSError):
            return list(presets.values())

        try:
            for fname in sorted(os.listdir(dir_fd)):
                if not fname.endswith(".json"):
                    continue
                stem = fname[:-5]
                if not is_valid_preset_id(stem):
                    continue
                file_path = self.storage_dir / fname
                try:
                    st = os.stat(fname, dir_fd=dir_fd, follow_symlinks=False)
                    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                        continue
                    raw_bytes = read_regular_file_dir_fd(dir_fd, fname)
                    data = json.loads(raw_bytes.decode("utf-8"))
                    if not isinstance(data, dict):
                        continue
                    preset = LayoutPreset.from_dict(data)
                    if not is_valid_preset_id(preset.id):
                        logger.warning("Skipping preset %s with invalid ID %r", file_path, preset.id)
                        continue
                    if preset.id != stem:
                        logger.warning(
                            "Skipping preset %s: ID %r does not match filename stem %r",
                            file_path,
                            preset.id,
                            stem,
                        )
                        continue
                    if preset.id in builtin_ids:
                        logger.warning("Skipping preset %s attempting to shadow built-in ID %r", file_path, preset.id)
                        continue
                    preset.is_builtin = False
                    presets[preset.id] = preset
                except Exception as e:
                    logger.warning("Failed to load preset from %s: %s", file_path, e)
        finally:
            os.close(dir_fd)

        return list(presets.values())

    def get_preset(self, preset_id: str) -> Optional[LayoutPreset]:
        """Retrieve a preset by validated ID."""
        if not is_valid_preset_id(preset_id):
            return None
        for p in self.list_presets():
            if p.id == preset_id:
                return p
        return None

    def save_preset(self, preset: LayoutPreset, overwrite: bool = False) -> Tuple[bool, str]:
        """Save a layout preset atomically using a single pinned storage directory descriptor."""
        errors = preset.validate()
        if errors:
            return False, f"Preset validation failed: {'; '.join(errors)}"

        builtin_ids = {p.id for p in get_curated_layout_presets()}
        if preset.is_builtin or preset.id in builtin_ids:
            return False, "Cannot overwrite built-in layout presets."

        try:
            dir_fd = open_validated_directory_fd(
                self.storage_dir, create=True, mode=0o755, label="preset storage directory"
            )
        except SafeFilesystemError as e:
            return False, str(e)
        except OSError as e:
            return False, f"Failed to open preset storage directory '{self.storage_dir}': {e}"

        expected_name = f"{preset.id}.json"
        target_file = self.storage_dir / expected_name
        try:
            try:
                existing_st = os.stat(expected_name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                existing_st = None
            if existing_st is not None:
                if stat.S_ISLNK(existing_st.st_mode):
                    return False, f"Security violation: preset file '{target_file}' is a symbolic link."
                if not stat.S_ISREG(existing_st.st_mode):
                    return False, f"Security violation: preset path '{target_file}' is not a regular file."
                if not overwrite:
                    return False, f"Preset '{preset.id}' already exists. Enable overwrite to replace."

            payload = json.dumps(preset.to_dict(), indent=2)
            ok_write, write_err = atomic_write_json_dir_fd(
                dir_fd, expected_name, payload, overwrite=overwrite, display_dir=self.storage_dir
            )
            if not ok_write:
                return False, write_err
            return True, f"Preset '{preset.name}' saved successfully."
        except Exception as e:
            return False, f"Failed to save preset: {e}"
        finally:
            os.close(dir_fd)

    def delete_preset(self, preset_id: str) -> Tuple[bool, str]:
        """Delete a custom preset from the user storage directory using a single pinned dir_fd."""
        if not is_valid_preset_id(preset_id):
            return False, f"Security check failed: invalid preset identifier '{preset_id}'."

        for p in get_curated_layout_presets():
            if p.id == preset_id:
                return False, "Built-in presets cannot be deleted."

        try:
            dir_fd = open_validated_directory_fd(
                self.storage_dir, create=False, label="preset storage directory"
            )
        except FileNotFoundError:
            return False, f"Preset storage directory '{self.storage_dir}' does not exist."
        except SafeFilesystemError as e:
            return False, str(e)
        except OSError as e:
            return False, f"Failed to open preset storage directory '{self.storage_dir}': {e}"

        expected_name = f"{preset_id}.json"
        target_file = self.storage_dir / expected_name
        try:
            try:
                target_st = os.stat(expected_name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                return False, f"Preset '{preset_id}' not found."

            if stat.S_ISLNK(target_st.st_mode):
                return False, f"Security violation: preset file '{target_file}' is a symbolic link."
            if not stat.S_ISREG(target_st.st_mode):
                return False, f"Security violation: preset path '{target_file}' is not a regular file."

            os.unlink(expected_name, dir_fd=dir_fd)
            return True, f"Preset '{preset_id}' deleted."
        except FileNotFoundError:
            return False, f"Preset '{preset_id}' not found."
        except Exception as e:
            return False, f"Failed to delete preset: {e}"
        finally:
            os.close(dir_fd)

    def export_preset(self, preset_id: str, target_file: Path) -> Tuple[bool, str]:
        """Export a validated preset to a safe external JSON file using a single pinned dir_fd."""
        if not is_valid_preset_id(preset_id):
            return False, f"Security check failed: invalid preset identifier '{preset_id}'."

        preset = self.get_preset(preset_id)
        if not preset:
            return False, f"Preset '{preset_id}' not found."

        target_path = Path(target_file)
        if ".." in target_path.parts or not target_path.name or target_path.name in (".", ".."):
            return False, f"Security violation: unsafe export destination '{target_path}'."

        try:
            dir_fd = open_validated_directory_fd(
                target_path.parent, create=True, mode=0o755, label="export destination directory"
            )
        except SafeFilesystemError as e:
            return False, str(e)
        except OSError as e:
            return False, f"Failed to open export destination directory '{target_path.parent}': {e}"

        try:
            payload = json.dumps(preset.to_dict(), indent=2)
            ok_write, write_err = atomic_write_json_dir_fd(
                dir_fd, target_path.name, payload, overwrite=True, display_dir=target_path.parent
            )
            if not ok_write:
                return False, write_err
            return True, f"Preset exported to {target_path}"
        except Exception as e:
            return False, f"Export failed: {e}"
        finally:
            os.close(dir_fd)

    def import_preset(self, source_file: Path) -> Tuple[bool, Optional[LayoutPreset], str]:
        """Import a preset from an external JSON file into user storage using a pinned dir_fd."""
        source_path = Path(source_file)
        if ".." in source_path.parts or not source_path.name or source_path.name in (".", ".."):
            return False, None, f"Security violation: unsafe import source '{source_path}'."

        try:
            src_dir_fd = open_validated_directory_fd(
                source_path.parent, create=False, label="import source directory"
            )
        except FileNotFoundError:
            return False, None, f"File {source_file} does not exist."
        except SafeFilesystemError as e:
            return False, None, str(e)
        except OSError as e:
            return False, None, f"Failed to open import source directory: {e}"

        try:
            try:
                raw_bytes = read_regular_file_dir_fd(src_dir_fd, source_path.name)
            except FileNotFoundError:
                return False, None, f"File {source_file} does not exist."
            data = json.loads(raw_bytes.decode("utf-8"))
            preset = LayoutPreset.from_dict(data)
            preset.is_builtin = False

            errors = preset.validate()
            if errors:
                return False, None, f"Imported preset invalid: {'; '.join(errors)}"

            ok, msg = self.save_preset(preset, overwrite=True)
            if not ok:
                return False, None, msg

            return True, preset, f"Imported preset '{preset.name}' successfully."
        except Exception as e:
            return False, None, f"Failed to parse preset file: {e}"
        finally:
            os.close(src_dir_fd)

    def check_missing_widgets(self, preset: LayoutPreset | str, installed_plugin_ids: Set[str] | Any) -> List[str]:
        """Return list of required widgets for preset that are missing on the system."""
        target_preset: Optional[LayoutPreset]
        if isinstance(preset, str):
            target_preset = self.get_preset(preset)
        else:
            target_preset = preset

        if not target_preset:
            return []

        # If installed_plugin_ids is a WidgetCatalogService or has is_widget_installed
        if hasattr(installed_plugin_ids, "is_widget_installed"):
            return [req for req in target_preset.required_widgets if not installed_plugin_ids.is_widget_installed(req)]

        missing: List[str] = []
        for req in target_preset.required_widgets:
            req_clean = req.replace("org.kde.plasma.", "").replace("org.kde.", "")
            found = False
            for inst in installed_plugin_ids:
                inst_clean = str(inst).replace("org.kde.plasma.", "").replace("org.kde.", "")
                if inst == req or inst_clean == req_clean:
                    found = True
                    break
            if not found:
                missing.append(req)
        return missing
