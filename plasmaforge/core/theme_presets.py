"""Theme preset data models, validation, curated presets, and persistent JSON storage."""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from plasmaforge.core.safe_fs import (
    SafeFilesystemError,
    _lstat_if_exists,
    atomic_write_json_dir_fd,
    ensure_validated_directory,
    open_validated_directory_fd,
    read_regular_file_dir_fd,
    validate_directory_chain,
)

SCHEMA_VERSION: int = 1
MAX_PRESET_FILE_SIZE_BYTES: int = 256 * 1024  # 256 KB
SAFE_ID_PATTERN = re.compile(r"\A[A-Za-z0-9_\-]{1,128}\Z")
HEX_COLOR_PATTERN = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")

FORBIDDEN_KEYS: Set[str] = {
    "exec", "command", "script", "shell", "run", "cmd", "eval", "system",
    "subprocess", "path", "executable", "post_install", "pre_install"
}


def is_valid_preset_id(preset_id: str) -> bool:
    """Validate a theme preset ID against a strict allowlist.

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
    return bool(SAFE_ID_PATTERN.match(preset_id))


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


def slugify_name(name: str) -> str:
    """Generate a safe, alphanumeric ID from a human-readable preset name."""
    clean = re.sub(r"[^a-zA-Z0-9_\-]+", "_", name.strip().lower()).strip("_")
    return clean or "custom_theme"


class ThemeValidationError(ValueError):
    """Raised when a theme preset fails validation."""


@dataclass
class ThemeColors:
    """Palette roles for Theme Studio: primary, background, surface, text, and secondary text."""

    primary: str = "#14b8a6"
    background: str = "#131518"
    surface: str = "#181b20"
    text: str = "#f3f4f6"
    secondary_text: str = "#9ca3af"

    def validate(self) -> List[str]:
        errors: List[str] = []
        for key, val in [
            ("primary", self.primary),
            ("background", self.background),
            ("surface", self.surface),
            ("text", self.text),
            ("secondary_text", self.secondary_text),
        ]:
            if not isinstance(val, str) or not HEX_COLOR_PATTERN.match(val):
                errors.append(f"Invalid hex color value '{val}' for '{key}'.")
        return errors

    def to_dict(self) -> Dict[str, str]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> ThemeColors:
        return cls(
            primary=str(data.get("primary", data.get("accent", "#14b8a6"))),
            background=str(data.get("background", data.get("bg", "#131518"))),
            surface=str(data.get("surface", "#181b20")),
            text=str(data.get("text", data.get("textPrimary", "#f3f4f6"))),
            secondary_text=str(data.get("secondary_text", data.get("secondaryText", "#9ca3af"))),
        )


@dataclass
class ThemeTypography:
    """Typography settings for Theme Studio: supported font family and base font size."""

    font_family: str = "Inter"
    font_size: int = 13

    def validate(self) -> List[str]:
        errors: List[str] = []
        if not self.font_family or not isinstance(self.font_family, str):
            errors.append("Font family must be a non-empty string.")
        elif len(self.font_family) > 120:
            errors.append(f"Font family name exceeds maximum length (120 chars).")

        if not isinstance(self.font_size, int) or not (9 <= self.font_size <= 24):
            errors.append(f"Font size {self.font_size} out of allowable bounds (9-24 pt).")
        return errors

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> ThemeTypography:
        try:
            sz = int(data.get("font_size", data.get("fontSize", 13)))
        except (ValueError, TypeError):
            sz = 13
        return cls(
            font_family=str(data.get("font_family", data.get("fontFamily", "Inter"))).strip() or "Inter",
            font_size=sz,
        )


@dataclass
class ThemePreset:
    """Complete, versioned JSON preset for Theme Studio."""

    id: str
    name: str
    description: str = ""
    colors: ThemeColors = field(default_factory=ThemeColors)
    typography: ThemeTypography = field(default_factory=ThemeTypography)
    border_radius: int = 6
    spacing_scale: float = 1.0
    schema_version: int = SCHEMA_VERSION
    is_builtin: bool = False

    def validate(self) -> List[str]:
        errors: List[str] = []
        if self.schema_version != SCHEMA_VERSION:
            errors.append(
                f"Unsupported schema version '{self.schema_version}'. Supported version is {SCHEMA_VERSION}."
            )
        if not is_valid_preset_id(self.id):
            errors.append(f"Invalid preset ID '{self.id}': must be alphanumeric with underscores or dashes.")
        if not self.name or len(self.name) > 100:
            errors.append("Preset name must be non-empty and under 100 characters.")

        errors.extend(self.colors.validate())
        errors.extend(self.typography.validate())

        if not isinstance(self.border_radius, int) or not (0 <= self.border_radius <= 32):
            errors.append(f"Border radius {self.border_radius} out of bounds (0-32px).")

        if not isinstance(self.spacing_scale, (int, float)) or not (0.5 <= float(self.spacing_scale) <= 2.5):
            errors.append(f"Spacing scale {self.spacing_scale} out of bounds (0.5-2.5).")

        return errors

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "colors": self.colors.to_dict(),
            "typography": self.typography.to_dict(),
            "border_radius": self.border_radius,
            "spacing_scale": round(float(self.spacing_scale), 2),
            "is_builtin": self.is_builtin,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any], is_builtin: bool = False) -> ThemePreset:
        for k in data.keys():
            if k.lower() in FORBIDDEN_KEYS:
                raise ThemeValidationError(f"Forbidden key '{k}' detected in theme preset.")

        schema_ver = int(data.get("schema_version", 1))
        if schema_ver != SCHEMA_VERSION:
            raise ThemeValidationError(
                f"Unsupported theme preset schema version {schema_ver}. Supported version is {SCHEMA_VERSION}."
            )

        colors_dict = data.get("colors")
        if not isinstance(colors_dict, dict):
            colors_dict = {}

        typo_dict = data.get("typography")
        if not isinstance(typo_dict, dict):
            typo_dict = {}

        try:
            radius = int(data.get("border_radius", data.get("borderRadius", 6)))
        except (ValueError, TypeError):
            radius = 6

        try:
            scale = float(data.get("spacing_scale", data.get("spacingScale", 1.0)))
        except (ValueError, TypeError):
            scale = 1.0

        preset = cls(
            id=str(data.get("id", "")).strip(),
            name=str(data.get("name", "")).strip(),
            description=str(data.get("description", "")).strip(),
            colors=ThemeColors.from_dict(colors_dict),
            typography=ThemeTypography.from_dict(typo_dict),
            border_radius=radius,
            spacing_scale=scale,
            schema_version=schema_ver,
            is_builtin=is_builtin,
        )

        validation_errors = preset.validate()
        if validation_errors:
            raise ThemeValidationError(f"Preset validation failed: {'; '.join(validation_errors)}")

        return preset


def get_builtin_theme_presets() -> List[ThemePreset]:
    """Curated built-in theme presets provided out-of-the-box."""
    return [
        ThemePreset(
            id="plasmaforge_teal",
            name="PlasmaForge Teal (Default)",
            description="The signature PlasmaForge dark slate theme with vibrant teal accents and balanced spacing.",
            colors=ThemeColors(
                primary="#14b8a6",
                background="#131518",
                surface="#181b20",
                text="#f3f4f6",
                secondary_text="#9ca3af",
            ),
            typography=ThemeTypography(font_family="Inter", font_size=13),
            border_radius=6,
            spacing_scale=1.0,
            is_builtin=True,
        ),
        ThemePreset(
            id="nordic_horizon",
            name="Nordic Horizon",
            description="Cool arctic dark slate with polar blue highlights and soft contrasts.",
            colors=ThemeColors(
                primary="#88c0d0",
                background="#242933",
                surface="#2e3440",
                text="#eceff4",
                secondary_text="#d8dee9",
            ),
            typography=ThemeTypography(font_family="Inter", font_size=13),
            border_radius=8,
            spacing_scale=1.0,
            is_builtin=True,
        ),
        ThemePreset(
            id="arch_minimalist",
            name="Arch Cyan",
            description="Sharp, distraction-free charcoal and Arch Linux cyan with compact density.",
            colors=ThemeColors(
                primary="#1793d1",
                background="#121417",
                surface="#1c1f24",
                text="#f5f5f5",
                secondary_text="#9ca3af",
            ),
            typography=ThemeTypography(font_family="Noto Sans", font_size=12),
            border_radius=4,
            spacing_scale=0.85,
            is_builtin=True,
        ),
        ThemePreset(
            id="paper_umber",
            name="Paper & Umber",
            description="Warm earthen palette designed to minimize eye strain during long reading sessions.",
            colors=ThemeColors(
                primary="#d97706",
                background="#1e1d1b",
                surface="#2a2825",
                text="#e7e5e4",
                secondary_text="#a8a29e",
            ),
            typography=ThemeTypography(font_family="Cantarell", font_size=14),
            border_radius=10,
            spacing_scale=1.15,
            is_builtin=True,
        ),
        ThemePreset(
            id="monochrome_matrix",
            name="Monochrome Studio",
            description="High-contrast grayscale workstation palette with crisp emerald status highlights.",
            colors=ThemeColors(
                primary="#10b981",
                background="#0f1115",
                surface="#181a20",
                text="#ffffff",
                secondary_text="#8b949e",
            ),
            typography=ThemeTypography(font_family="JetBrains Mono", font_size=13),
            border_radius=6,
            spacing_scale=1.0,
            is_builtin=True,
        ),
    ]


class ThemePresetManager:
    """Manages discovery, saving, loading, deletion, and importing of Theme Studio presets."""

    def __init__(self, storage_dir: Optional[Path] = None) -> None:
        if storage_dir is not None:
            self.storage_dir = Path(storage_dir)
        else:
            xdg_data = os.environ.get("XDG_DATA_HOME")
            if xdg_data:
                self.storage_dir = Path(xdg_data) / "plasmaforge" / "theme_presets"
            else:
                self.storage_dir = Path.home() / ".local" / "share" / "plasmaforge" / "theme_presets"
        # Do not eagerly mkdir() in __init__ so symlinked ancestors can never be created or traversed.
        self._builtin_presets = {p.id: p for p in get_builtin_theme_presets()}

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
        file_path = self.storage_dir / expected_name
        file_st = _lstat_if_exists(file_path)
        if file_st is not None:
            if stat.S_ISLNK(file_st.st_mode):
                return (
                    False,
                    None,
                    f"Security violation: preset file '{file_path}' is a symbolic link.",
                )
            if not stat.S_ISREG(file_st.st_mode):
                return (
                    False,
                    None,
                    f"Security violation: preset path '{file_path}' is not a regular file.",
                )
        elif must_exist:
            return False, None, f"Preset file '{preset_id}' not found."

        try:
            resolved_target = file_path.resolve()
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

        return True, file_path, ""

    def list_presets(self) -> List[ThemePreset]:
        """Return combined list of built-in presets and validated user-created presets."""
        presets: Dict[str, ThemePreset] = dict(self._builtin_presets)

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
                try:
                    st = os.stat(fname, dir_fd=dir_fd, follow_symlinks=False)
                    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                        continue
                    if st.st_size > MAX_PRESET_FILE_SIZE_BYTES:
                        continue
                    raw_bytes = read_regular_file_dir_fd(
                        dir_fd, fname, max_bytes=MAX_PRESET_FILE_SIZE_BYTES
                    )
                    data = json.loads(raw_bytes.decode("utf-8"))
                    if not isinstance(data, dict):
                        continue
                    raw_id = data.get("id")
                    if not isinstance(raw_id, str) or not is_valid_preset_id(raw_id):
                        continue
                    if raw_id != stem or raw_id in self._builtin_presets:
                        continue
                    preset = ThemePreset.from_dict(data, is_builtin=False)
                    if not is_valid_preset_id(preset.id) or preset.id != stem or preset.id in self._builtin_presets:
                        continue
                    presets[preset.id] = preset
                except Exception:
                    # Gracefully skip malformed, incompatible, or corrupted files
                    continue
        finally:
            os.close(dir_fd)

        return list(presets.values())

    def get_preset(self, preset_id: str) -> Optional[ThemePreset]:
        """Retrieve a preset by validated identifier."""
        if not is_valid_preset_id(preset_id):
            return None
        for p in self.list_presets():
            if p.id == preset_id:
                return p
        return None

    def save_preset(self, preset: ThemePreset, overwrite: bool = False) -> tuple[bool, str]:
        """Persist a theme preset to JSON using a single pinned storage directory descriptor."""
        errors = preset.validate()
        if errors:
            return False, f"Preset validation failed: {'; '.join(errors)}"

        if preset.id in self._builtin_presets:
            return False, f"Cannot overwrite built-in preset '{preset.name}'. Please choose a different name."

        try:
            dir_fd = open_validated_directory_fd(
                self.storage_dir, create=True, mode=0o755, label="preset storage directory"
            )
        except SafeFilesystemError as e:
            return False, str(e)
        except OSError as e:
            return False, f"Failed to open preset storage directory '{self.storage_dir}': {e}"

        expected_name = f"{preset.id}.json"
        file_path = self.storage_dir / expected_name
        try:
            try:
                existing_st = os.stat(expected_name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                existing_st = None
            if existing_st is not None:
                if stat.S_ISLNK(existing_st.st_mode):
                    return False, f"Security violation: preset file '{file_path}' is a symbolic link."
                if not stat.S_ISREG(existing_st.st_mode):
                    return False, f"Security violation: preset path '{file_path}' is not a regular file."
                if not overwrite:
                    return False, f"Preset '{preset.name}' already exists. Confirm overwrite to replace."

            data = preset.to_dict()
            data["is_builtin"] = False
            payload = json.dumps(data, indent=2)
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

    def delete_preset(self, preset_id: str) -> tuple[bool, str]:
        """Delete a user-created preset file using a single pinned storage directory descriptor."""
        if not is_valid_preset_id(preset_id):
            return False, f"Security check failed: invalid preset identifier '{preset_id}'."

        if preset_id in self._builtin_presets:
            return False, "Cannot delete built-in presets."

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
        file_path = self.storage_dir / expected_name
        try:
            try:
                target_st = os.stat(expected_name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                return False, f"Preset file '{preset_id}' not found."

            if stat.S_ISLNK(target_st.st_mode):
                return False, f"Security violation: preset file '{file_path}' is a symbolic link."
            if not stat.S_ISREG(target_st.st_mode):
                return False, f"Security violation: preset path '{file_path}' is not a regular file."

            os.unlink(expected_name, dir_fd=dir_fd)
            return True, "Preset deleted successfully."
        except FileNotFoundError:
            return False, f"Preset file '{preset_id}' not found."
        except Exception as e:
            return False, f"Failed to delete preset: {e}"
        finally:
            os.close(dir_fd)

    def import_preset_json(self, json_str: str) -> tuple[bool, str, Optional[ThemePreset]]:
        """Validate and import a JSON preset string without mutating system configuration."""
        if not json_str or not json_str.strip():
            return False, "Cannot import empty preset data.", None

        if len(json_str.encode("utf-8")) > MAX_PRESET_FILE_SIZE_BYTES:
            return False, f"Preset exceeds {MAX_PRESET_FILE_SIZE_BYTES // 1024} KB limit.", None

        try:
            data = json.loads(json_str)
        except Exception as e:
            return False, f"Malformed JSON: {e}", None

        if not isinstance(data, dict):
            return False, "Preset root must be a JSON object.", None

        try:
            preset = ThemePreset.from_dict(data, is_builtin=False)
        except Exception as e:
            return False, f"Invalid preset format: {e}", None

        # Avoid clashing with built-in IDs
        if preset.id in self._builtin_presets:
            preset.id = f"{preset.id}_imported"

        ok, msg = self.save_preset(preset, overwrite=True)
        return ok, msg, (preset if ok else None)

    def import_preset_file(self, file_path: Path) -> tuple[bool, str, Optional[ThemePreset]]:
        """Import preset from a file path using a pinned directory descriptor."""
        source_path = Path(file_path)
        if ".." in source_path.parts or not source_path.name or source_path.name in (".", ".."):
            return False, f"Security violation: unsafe import source '{source_path}'.", None

        try:
            src_dir_fd = open_validated_directory_fd(
                source_path.parent, create=False, label="import source directory"
            )
        except FileNotFoundError:
            return False, f"File does not exist: {file_path}", None
        except SafeFilesystemError as e:
            return False, str(e), None
        except OSError as e:
            return False, f"Error reading file: {e}", None

        try:
            try:
                raw_bytes = read_regular_file_dir_fd(
                    src_dir_fd, source_path.name, max_bytes=MAX_PRESET_FILE_SIZE_BYTES
                )
            except FileNotFoundError:
                return False, f"File does not exist: {file_path}", None
            except SafeFilesystemError as e:
                return False, str(e), None
            return self.import_preset_json(raw_bytes.decode("utf-8"))
        except Exception as e:
            return False, f"Error reading file: {e}", None
        finally:
            os.close(src_dir_fd)

    def export_preset(self, preset_id: str, dest_path: Path) -> tuple[bool, str]:
        """Export validated preset to a safe JSON destination path using a single pinned dir_fd."""
        if not is_valid_preset_id(preset_id):
            return False, f"Security check failed: invalid preset identifier '{preset_id}'."

        preset = self.get_preset(preset_id)
        if not preset:
            return False, f"Preset '{preset_id}' not found."

        target_path = Path(dest_path)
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
            data = preset.to_dict()
            payload = json.dumps(data, indent=2)
            ok_write, write_err = atomic_write_json_dir_fd(
                dir_fd, target_path.name, payload, overwrite=True, display_dir=target_path.parent
            )
            if not ok_write:
                return False, write_err
            return True, f"Preset exported to {target_path.name}"
        except Exception as e:
            return False, f"Export failed: {e}"
        finally:
            os.close(dir_fd)
