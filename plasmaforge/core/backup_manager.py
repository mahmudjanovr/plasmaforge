"""Safe snapshot and rollback engine for KDE Plasma configuration files.

Creates versioned, cryptographic-integrity-verified snapshots of KDE
configuration files using atomic staging, lstat/S_ISREG symlink protection,
and atomic temp-file replacement on restore.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Set

from plasmaforge.core.system_info import detect_plasma_version


# Standard KDE configuration files that define the desktop environment state
SAFE_KDE_CONFIG_FILES = [
    "kdeglobals",
    "plasmarc",
    "plasma-org.kde.plasma.desktop-appletsrc",
    "kwinrc",
    "kglobalshortcutsrc",
    "kcminputrc",
]

# Strict snapshot ID pattern: letters, numbers, underscores, and dashes only
SAFE_SNAPSHOT_ID_REGEX = re.compile(r"^[a-zA-Z0-9_-]+$")
SAFE_SHA256_REGEX = re.compile(r"^[0-9a-fA-F]{64}$")

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_BINARY = getattr(os, "O_BINARY", 0)
_SAFE_MODE_MASK = 0o777  # Strips setuid, setgid, and sticky bits


@dataclass
class FileEntry:
    """Metadata for an individual snapshot file."""

    name: str
    sha256: str
    size_bytes: int


@dataclass
class SnapshotMetadata:
    """Metadata for a complete snapshot bundle."""

    id: str
    created_at: str
    description: str
    plasma_version: str
    file_count: int
    total_size_bytes: int
    files: List[FileEntry] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        d = asdict(self)
        d["files"] = [asdict(f) for f in self.files]
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, object]) -> SnapshotMetadata:
        if not isinstance(data, dict):
            raise ValueError("Snapshot manifest root must be a JSON object.")
        if not isinstance(data.get("id"), str) or not data["id"].strip():
            raise ValueError("Snapshot manifest 'id' must be a non-empty string.")
        if not isinstance(data.get("created_at"), str) or not data["created_at"].strip():
            raise ValueError("Snapshot manifest 'created_at' must be a non-empty string.")

        raw_files = data.get("files")
        if not isinstance(raw_files, list):
            raise ValueError("Snapshot manifest 'files' must be a list.")

        files: List[FileEntry] = []
        for idx, item in enumerate(raw_files):
            if not isinstance(item, dict):
                raise ValueError(f"Manifest file entry #{idx} must be an object.")
            name = item.get("name")
            sha = item.get("sha256")
            size = item.get("size_bytes")
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"Manifest file entry #{idx} has invalid or empty 'name'.")
            if not isinstance(sha, str) or not SAFE_SHA256_REGEX.match(sha):
                raise ValueError(f"Manifest file entry '{name}' has invalid SHA256 format.")
            if not isinstance(size, int) or isinstance(size, bool) or size < 0:
                raise ValueError(f"Manifest file entry '{name}' has invalid 'size_bytes'.")
            files.append(FileEntry(name=name, sha256=sha.lower(), size_bytes=size))

        file_count = data.get("file_count", len(files))
        if not isinstance(file_count, int) or isinstance(file_count, bool) or file_count < 0:
            raise ValueError("Snapshot manifest 'file_count' must be a non-negative integer.")

        total_size = data.get("total_size_bytes", sum(f.size_bytes for f in files))
        if not isinstance(total_size, int) or isinstance(total_size, bool) or total_size < 0:
            raise ValueError("Snapshot manifest 'total_size_bytes' must be a non-negative integer.")

        description = data.get("description", "")
        if not isinstance(description, str):
            raise ValueError("Snapshot manifest 'description' must be a string.")

        plasma_version = data.get("plasma_version", "6.x")
        if not isinstance(plasma_version, str):
            raise ValueError("Snapshot manifest 'plasma_version' must be a string.")

        return cls(
            id=data["id"],
            created_at=data["created_at"],
            description=description,
            plasma_version=plasma_version,
            file_count=file_count,
            total_size_bytes=total_size,
            files=files,
        )


def _lstat_if_exists(path: Path) -> Optional[os.stat_result]:
    """Return lstat result for path, or None if it does not exist."""
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _is_regular_file_no_follow(path: Path) -> bool:
    """Return True iff path exists and is a regular file (never a symlink or special file)."""
    st = _lstat_if_exists(path)
    return st is not None and stat.S_ISREG(st.st_mode)


def _assert_safe_regular_or_absent(path: Path, label: str) -> Optional[os.stat_result]:
    """Raise ValueError if path is a symlink or non-regular file; return lstat or None."""
    st = _lstat_if_exists(path)
    if st is None:
        return None
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"Security violation: {label} '{path.name}' is a symbolic link.")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Security violation: {label} '{path.name}' is not a regular file.")
    return st


def _assert_safe_regular_exists(path: Path, label: str) -> os.stat_result:
    """Raise FileNotFoundError/ValueError unless path exists and is a regular non-symlink file."""
    st = _assert_safe_regular_or_absent(path, label)
    if st is None:
        raise FileNotFoundError(f"{label} '{path}' does not exist.")
    return st


def _open_regular_readonly(path: Path, label: str) -> tuple[int, os.stat_result]:
    """Open path read-only without following symlinks and verify fstat is S_ISREG."""
    try:
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW | _O_BINARY)
    except OSError as e:
        st = _lstat_if_exists(path)
        if st is not None and stat.S_ISLNK(st.st_mode):
            raise ValueError(f"Security violation: {label} '{path.name}' is a symbolic link.") from e
        raise

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise ValueError(f"Security violation: {label} '{path.name}' is not a regular file.")
        return fd, st
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _compute_sha256(path: Path) -> str:
    """Compute sha256 checksum of a regular file without following symlinks."""
    fd, _ = _open_regular_readonly(path, "file")
    h = hashlib.sha256()
    with os.fdopen(fd, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _fsync_directory(directory: Path) -> None:
    """Best-effort fsync of parent directory for rename durability."""
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def atomic_write_text(dest: Path, content: str, encoding: str = "utf-8") -> None:
    """Atomically write UTF-8 text to dest on the same filesystem.

    Refuses to overwrite symbolic links or non-regular files. Preserves the
    existing file mode (stripped of special bits) if dest already exists.
    """
    parent = dest.parent
    parent_st = _lstat_if_exists(parent)
    if parent_st is not None and stat.S_ISLNK(parent_st.st_mode):
        raise ValueError(f"Security violation: parent directory '{parent}' is a symbolic link.")
    parent.mkdir(parents=True, exist_ok=True)

    dest_st = _assert_safe_regular_or_absent(dest, "destination file")
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding=encoding,
            dir=parent,
            prefix=f".{dest.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(content)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())

        if dest_st is not None:
            os.chmod(tmp_path, stat.S_IMODE(dest_st.st_mode) & _SAFE_MODE_MASK)

        # Re-check destination immediately before replace (narrow TOCTOU window)
        _assert_safe_regular_or_absent(dest, "destination file")
        os.replace(tmp_path, dest)
        tmp_path = None
        _fsync_directory(parent)
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def atomic_copy_file(src: Path, dest: Path) -> None:
    """Atomically copy a regular file to dest on the same filesystem without following symlinks.

    Permission policy:
    - If dest already exists as a regular file, preserve dest's permission bits
      (masked with 0o777 to strip setuid/setgid/sticky).
    - Otherwise preserve src's permission bits (masked with 0o777) and timestamps.
    """
    parent = dest.parent
    parent_st = _lstat_if_exists(parent)
    if parent_st is not None and stat.S_ISLNK(parent_st.st_mode):
        raise ValueError(f"Security violation: destination directory '{parent}' is a symbolic link.")
    parent.mkdir(parents=True, exist_ok=True)

    dest_st = _assert_safe_regular_or_absent(dest, "destination file")
    src_fd, src_st = _open_regular_readonly(src, "source file")

    tmp_path: Optional[Path] = None
    try:
        with os.fdopen(src_fd, "rb") as in_f:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=parent,
                prefix=f".{dest.name}.",
                suffix=".tmp",
                delete=False,
            ) as out_f:
                tmp_path = Path(out_f.name)
                shutil.copyfileobj(in_f, out_f, length=65536)
                out_f.flush()
                os.fsync(out_f.fileno())

        target_mode = (
            stat.S_IMODE(dest_st.st_mode)
            if dest_st is not None
            else stat.S_IMODE(src_st.st_mode)
        ) & _SAFE_MODE_MASK
        os.chmod(tmp_path, target_mode)
        try:
            os.utime(tmp_path, ns=(src_st.st_atime_ns, src_st.st_mtime_ns))
        except OSError:
            pass

        _assert_safe_regular_or_absent(dest, "destination file")
        os.replace(tmp_path, dest)
        tmp_path = None
        _fsync_directory(parent)
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _is_valid_manifest_filename(name: str) -> bool:
    """Return True iff name is a bare filename inside SAFE_KDE_CONFIG_FILES."""
    if not name or not name.strip() or name != name.strip():
        return False
    if "/" in name or "\\" in name or "\x00" in name:
        return False
    p = Path(name)
    if p.is_absolute() or any(part in ("..", "") for part in p.parts) or len(p.parts) != 1:
        return False
    return name in SAFE_KDE_CONFIG_FILES


class BackupManager:
    """Safe manager for creating, inspecting, and verifying KDE config snapshots."""

    def __init__(
        self,
        backup_root: Optional[Path] = None,
        source_config_dir: Optional[Path] = None,
    ) -> None:
        if backup_root is not None:
            self.backup_root = Path(backup_root)
        else:
            xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
            data_base = Path(xdg_data) if xdg_data else (Path.home() / ".local" / "share")
            self.backup_root = data_base / "plasmaforge" / "snapshots"

        if source_config_dir is not None:
            self.source_config_dir = Path(source_config_dir)
        else:
            xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
            self.source_config_dir = Path(xdg_config) if xdg_config else (Path.home() / ".config")

        self.backup_root.mkdir(parents=True, exist_ok=True)

    def _allocate_snapshot_id(self, now: datetime, use_nonce: bool = False) -> str:
        import secrets

        base_id = f"snap_{now.strftime('%Y%m%d_%H%M%S')}"
        if not use_nonce and _lstat_if_exists(self.backup_root / base_id) is None:
            return base_id
        for _ in range(32):
            candidate = f"{base_id}_{secrets.token_hex(6)}"
            if _lstat_if_exists(self.backup_root / candidate) is None:
                return candidate
        raise RuntimeError(f"Exhausted snapshot ID collision retries for base '{base_id}'.")

    def create_snapshot(
        self,
        description: str = "Manual Safe Snapshot",
        plasma_version: Optional[str] = None,
    ) -> SnapshotMetadata:
        """Create a verified snapshot atomically via a staging directory in backup_root.

        Refuses symlink and non-regular source files. Cleans up the staging
        directory on any error so partial snapshots are never left behind.
        """
        src_root_st = _lstat_if_exists(self.source_config_dir)
        if src_root_st is not None and stat.S_ISLNK(src_root_st.st_mode):
            raise ValueError(
                f"Security violation: source config directory '{self.source_config_dir}' is a symbolic link."
            )

        self.backup_root.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)
        snap_id = self._allocate_snapshot_id(now)
        staging_dir = Path(
            tempfile.mkdtemp(prefix=f".staging_{snap_id}_", dir=self.backup_root)
        )

        try:
            files_dir = staging_dir / "files"
            files_dir.mkdir(parents=True, exist_ok=True)

            copied_entries: List[FileEntry] = []
            total_size = 0
            resolved_src_root = (
                self.source_config_dir.resolve()
                if self.source_config_dir.exists()
                else None
            )

            for filename in SAFE_KDE_CONFIG_FILES:
                src = self.source_config_dir / filename
                st = _lstat_if_exists(src)
                if st is None:
                    continue
                if stat.S_ISLNK(st.st_mode):
                    raise ValueError(
                        f"Security violation: refusing to snapshot symlink '{filename}'."
                    )
                if not stat.S_ISREG(st.st_mode):
                    raise ValueError(
                        f"Security violation: refusing to snapshot non-regular file '{filename}'."
                    )
                if resolved_src_root is not None:
                    try:
                        src.resolve().relative_to(resolved_src_root)
                    except ValueError as e:
                        raise ValueError(
                            f"Security violation: source file '{filename}' escapes config directory."
                        ) from e

                dest = files_dir / filename
                atomic_copy_file(src, dest)
                sha = _compute_sha256(dest)
                size = os.lstat(dest).st_size
                total_size += size
                copied_entries.append(
                    FileEntry(name=filename, sha256=sha, size_bytes=size)
                )

            resolved_plasma = (
                plasma_version if plasma_version is not None else detect_plasma_version()
            )
            metadata = SnapshotMetadata(
                id=snap_id,
                created_at=now.isoformat(),
                description=description,
                plasma_version=resolved_plasma,
                file_count=len(copied_entries),
                total_size_bytes=total_size,
                files=copied_entries,
            )

            manifest_path = staging_dir / "manifest.json"
            atomic_write_text(manifest_path, json.dumps(metadata.to_dict(), indent=2))

            # Promote staging directory to final snapshot path without overwriting existing snapshot
            import errno as _errno

            for _ in range(32):
                final_dir = self.backup_root / metadata.id
                if _lstat_if_exists(final_dir) is not None:
                    metadata.id = self._allocate_snapshot_id(now, use_nonce=True)
                    atomic_write_text(manifest_path, json.dumps(metadata.to_dict(), indent=2))
                    continue
                try:
                    os.rename(staging_dir, final_dir)
                    staging_dir = None  # type: ignore[assignment]
                    _fsync_directory(self.backup_root)
                    return metadata
                except PermissionError:
                    raise
                except OSError as e:
                    if e.errno in (_errno.EACCES, _errno.EPERM, _errno.EROFS):
                        raise
                    if _lstat_if_exists(final_dir) is not None or e.errno in (
                        _errno.EEXIST,
                        _errno.ENOTEMPTY,
                    ):
                        metadata.id = self._allocate_snapshot_id(now, use_nonce=True)
                        atomic_write_text(manifest_path, json.dumps(metadata.to_dict(), indent=2))
                        continue
                    raise

            raise RuntimeError(
                f"Exhausted snapshot staging promotion retries after 32 attempts (last id: '{metadata.id}')."
            )
        finally:
            if staging_dir is not None and staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)

    def is_valid_snapshot_id(self, snap_id: str) -> bool:
        """Validate that a snapshot ID contains only safe alphanumeric/underscore/dash characters."""
        if not snap_id or not isinstance(snap_id, str):
            return False
        clean = snap_id.strip()
        if not clean or len(clean) > 128:
            return False
        if not SAFE_SNAPSHOT_ID_REGEX.match(clean):
            return False
        if ".." in clean or "/" in clean or "\\" in clean or "\x00" in clean:
            return False
        return True

    def get_snapshot_path(self, snap_id: str) -> tuple[bool, Path, str]:
        """Validate and resolve a snapshot directory strictly inside backup_root (rejecting symlinks)."""
        if not self.is_valid_snapshot_id(snap_id):
            return False, Path(), f"Invalid snapshot identifier '{snap_id}'."

        clean = snap_id.strip()
        target = self.backup_root / clean
        st = _lstat_if_exists(target)
        if st is not None and stat.S_ISLNK(st.st_mode):
            return False, Path(), f"Security violation: snapshot '{clean}' is a symbolic link."

        try:
            resolved_target = target.resolve()
            resolved_root = self.backup_root.resolve()
        except Exception as e:
            return False, Path(), f"Failed to resolve path: {e}"

        if resolved_target == resolved_root or not resolved_target.is_relative_to(resolved_root):
            return False, Path(), f"Security violation: path traversal detected for '{snap_id}'."

        return True, resolved_target, ""

    def delete_snapshot(
        self, snap_id: str, protected_ids: Optional[Set[str]] = None
    ) -> tuple[bool, str]:
        """Safely delete a snapshot folder and its contents."""
        valid_id, target_dir, err = self.get_snapshot_path(snap_id)
        if not valid_id:
            return False, err

        clean_id = snap_id.strip()
        normalized_protected = {p.strip() for p in protected_ids if isinstance(p, str)} if protected_ids else set()
        if clean_id in normalized_protected:
            return False, f"Cannot delete snapshot '{clean_id}': it is protected by an active transaction."

        if not target_dir.is_dir():
            return False, f"Snapshot '{clean_id}' does not exist on disk."

        manifest_path = target_dir / "manifest.json"
        if not _is_regular_file_no_follow(manifest_path):
            return False, f"Refusing to delete: snapshot '{clean_id}' is missing a valid manifest file."

        try:
            shutil.rmtree(target_dir)
            if target_dir.exists():
                return False, f"Failed to completely remove snapshot directory '{clean_id}'."
            return True, f"Snapshot '{clean_id}' deleted successfully."
        except Exception as e:
            return False, f"Error deleting snapshot '{clean_id}': {e}"

    def delete_snapshots(
        self, snap_ids: List[str], protected_ids: Optional[Set[str]] = None
    ) -> tuple[int, List[str]]:
        """Safely delete multiple snapshots, returning count of deleted and list of error messages."""
        deleted_count = 0
        errors: List[str] = []
        for sid in snap_ids:
            ok, msg = self.delete_snapshot(sid, protected_ids=protected_ids)
            if ok:
                deleted_count += 1
            else:
                errors.append(msg)
        return deleted_count, errors

    def list_snapshots(self) -> List[SnapshotMetadata]:
        """List all valid snapshots in the backup directory, sorted newest first."""
        if not self.backup_root.is_dir():
            return []

        results: List[SnapshotMetadata] = []
        for snap_dir in sorted(self.backup_root.iterdir(), reverse=True):
            if snap_dir.name.startswith("."):
                continue
            st = _lstat_if_exists(snap_dir)
            if st is None or stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                continue
            manifest = snap_dir / "manifest.json"
            if _is_regular_file_no_follow(manifest):
                try:
                    with open(manifest, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        results.append(SnapshotMetadata.from_dict(data))
                except Exception:
                    continue

        results.sort(key=lambda s: (s.created_at, s.id), reverse=True)
        return results

    def verify_snapshot_integrity(self, snap_id: str) -> tuple[bool, List[str]]:
        """Strictly verify manifest schema, allowlist, sizes, counts, extra files, and SHA256."""
        valid_id, snap_dir, err = self.get_snapshot_path(snap_id)
        if not valid_id:
            return False, [err]

        clean_id = snap_id.strip()
        manifest_path = snap_dir / "manifest.json"
        if not _is_regular_file_no_follow(manifest_path):
            return False, ["Manifest file missing or invalid (non-regular/symlink)."]

        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            metadata = SnapshotMetadata.from_dict(data)
        except Exception as e:
            return False, [f"Manifest corrupted: {e}"]

        errors: List[str] = []
        if metadata.id != clean_id:
            errors.append(
                f"Manifest id '{metadata.id}' does not match snapshot directory '{clean_id}'."
            )

        if metadata.file_count != len(metadata.files):
            errors.append(
                f"Manifest file_count mismatch: expected {metadata.file_count}, found {len(metadata.files)}."
            )

        files_dir = snap_dir / "files"
        files_dir_st = _lstat_if_exists(files_dir)
        if files_dir_st is None or not stat.S_ISDIR(files_dir_st.st_mode) or stat.S_ISLNK(files_dir_st.st_mode):
            errors.append("Snapshot 'files' directory is missing or invalid.")
            return False, errors

        resolved_files_dir = files_dir.resolve()
        seen_names: Set[str] = set()
        computed_total_size = 0

        for entry in metadata.files:
            if not _is_valid_manifest_filename(entry.name):
                errors.append(
                    f"Manifest entry '{entry.name}' is not allowed (invalid name or not in allowlist)."
                )
                continue
            if entry.name in seen_names:
                errors.append(f"Duplicate manifest entry: '{entry.name}'.")
                continue
            seen_names.add(entry.name)

            file_path = files_dir / entry.name
            st = _lstat_if_exists(file_path)
            if st is None:
                errors.append(f"Snapshot file missing: {entry.name}")
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                errors.append(f"Snapshot file '{entry.name}' is a symlink or non-regular file.")
                continue
            if not file_path.resolve().is_relative_to(resolved_files_dir):
                errors.append(f"Snapshot file '{entry.name}' escapes snapshot files directory.")
                continue

            if st.st_size != entry.size_bytes:
                errors.append(
                    f"Size mismatch for {entry.name}: expected {entry.size_bytes}, got {st.st_size}."
                )
            computed_total_size += st.st_size

            try:
                actual_sha = _compute_sha256(file_path)
            except Exception as e:
                errors.append(f"Failed to hash {entry.name}: {e}")
                continue

            if actual_sha.lower() != entry.sha256.lower():
                errors.append(
                    f"Integrity check failed for {entry.name}: hash mismatch."
                )

        if metadata.total_size_bytes != computed_total_size:
            errors.append(
                f"Manifest total_size_bytes mismatch: expected {metadata.total_size_bytes}, got {computed_total_size}."
            )

        # Detect unexpected extra files in files/
        try:
            for child in files_dir.iterdir():
                if child.name not in seen_names:
                    errors.append(f"Unexpected extra file in snapshot: '{child.name}'.")
        except OSError as e:
            errors.append(f"Failed to scan snapshot files directory: {e}")

        return (len(errors) == 0), errors

    def dry_run_diff(self, snap_id: str) -> Dict[str, object]:
        """Compute differences between snapshot and current live configuration without writing anything."""
        valid_id, snap_dir, err = self.get_snapshot_path(snap_id)
        if not valid_id:
            return {"error": err}

        manifest_path = snap_dir / "manifest.json"
        if not _is_regular_file_no_follow(manifest_path):
            return {"error": f"Snapshot {snap_id} not found."}

        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                metadata = SnapshotMetadata.from_dict(json.load(f))
        except Exception as e:
            return {"error": f"Snapshot manifest corrupted: {e}"}

        diff_summary: Dict[str, object] = {
            "snapshot_id": snap_id.strip(),
            "created_at": metadata.created_at,
            "description": metadata.description,
            "identical_files": 0,
            "modified_files": 0,
            "missing_in_live": 0,
            "file_diffs": {},
        }

        files_dir = snap_dir / "files"
        for entry in metadata.files:
            if not _is_valid_manifest_filename(entry.name):
                continue
            snap_file = files_dir / entry.name
            live_file = self.source_config_dir / entry.name

            if not _is_regular_file_no_follow(snap_file):
                continue

            snap_text = snap_file.read_text(encoding="utf-8", errors="replace")

            if not _is_regular_file_no_follow(live_file):
                diff_summary["missing_in_live"] += 1  # type: ignore[operator]
                diff_summary["file_diffs"][entry.name] = {  # type: ignore[index]
                    "status": "missing_in_live",
                    "diff": f"File {entry.name} does not exist in live environment.",
                }
                continue

            live_text = live_file.read_text(encoding="utf-8", errors="replace")

            if snap_text == live_text:
                diff_summary["identical_files"] += 1  # type: ignore[operator]
                diff_summary["file_diffs"][entry.name] = {  # type: ignore[index]
                    "status": "identical",
                    "diff": "",
                }
            else:
                diff_summary["modified_files"] += 1  # type: ignore[operator]
                udiff = list(
                    difflib.unified_diff(
                        live_text.splitlines(keepends=True),
                        snap_text.splitlines(keepends=True),
                        fromfile=f"live/{entry.name}",
                        tofile=f"snapshot/{entry.name}",
                        n=2,
                    )
                )
                diff_summary["file_diffs"][entry.name] = {  # type: ignore[index]
                    "status": "modified",
                    "diff": "".join(udiff[:40]),
                }

        return diff_summary

    def restore_snapshot(
        self, snap_id: str, file_whitelist: Optional[List[str]] = None
    ) -> tuple[bool, str]:
        """Atomically restore KDE configuration files from a verified snapshot.

        Performs full pre-flight symlink and containment checks before writing
        any file, then writes each file via a same-filesystem temp file +
        fsync + os.replace. Preserves existing destination permissions (masked
        with 0o777) or snapshot permissions if the destination did not exist.
        """
        valid_id, snap_dir, err = self.get_snapshot_path(snap_id)
        if not valid_id:
            return False, err

        clean_id = snap_id.strip()
        if not snap_dir.is_dir():
            return False, f"Snapshot '{clean_id}' does not exist."

        valid, errors = self.verify_snapshot_integrity(clean_id)
        if not valid:
            return False, f"Refusing restore: snapshot integrity failed ({'; '.join(errors)})"

        src_root_st = _lstat_if_exists(self.source_config_dir)
        if src_root_st is not None and stat.S_ISLNK(src_root_st.st_mode):
            return False, f"Security violation: destination config directory '{self.source_config_dir}' is a symbolic link."

        manifest_path = snap_dir / "manifest.json"
        with open(manifest_path, "r", encoding="utf-8") as f:
            metadata = SnapshotMetadata.from_dict(json.load(f))

        files_dir = snap_dir / "files"
        allowed = set(SAFE_KDE_CONFIG_FILES)
        if file_whitelist is not None:
            allowed = allowed.intersection(set(file_whitelist))

        entries_to_restore = [e for e in metadata.files if e.name in allowed]
        if not entries_to_restore:
            return False, "No matching configuration files found to restore."

        # Pre-flight validation for ALL files before writing anything
        self.source_config_dir.mkdir(parents=True, exist_ok=True)
        resolved_cfg_root = self.source_config_dir.resolve()
        resolved_files_dir = files_dir.resolve()

        for entry in entries_to_restore:
            if not _is_valid_manifest_filename(entry.name):
                return False, f"Security violation: invalid restore filename '{entry.name}'."
            snap_file = files_dir / entry.name
            try:
                _assert_safe_regular_exists(snap_file, "snapshot file")
            except (FileNotFoundError, ValueError) as e:
                return False, str(e)
            if not snap_file.resolve().is_relative_to(resolved_files_dir):
                return False, f"Security violation: snapshot file '{entry.name}' escapes snapshot root."

            dest = self.source_config_dir / entry.name
            try:
                _assert_safe_regular_or_absent(dest, "restore destination")
            except ValueError as e:
                return False, str(e)
            if not dest.resolve().is_relative_to(resolved_cfg_root):
                return False, f"Security violation: destination '{entry.name}' escapes config directory."

        restored_files: List[str] = []
        for entry in entries_to_restore:
            snap_file = files_dir / entry.name
            dest = self.source_config_dir / entry.name
            try:
                atomic_copy_file(snap_file, dest)
                restored_files.append(entry.name)
            except Exception as e:
                return (
                    False,
                    f"Partial restore failure on '{entry.name}' ({type(e).__name__}: {e}); "
                    f"{len(restored_files)}/{len(entries_to_restore)} files written: {restored_files}.",
                )

        return True, f"Successfully restored {len(restored_files)} configuration files from {clean_id}."
