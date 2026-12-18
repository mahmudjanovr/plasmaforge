"""Descriptor-pinned, symlink-safe filesystem foundation for PlasmaForge.

All directory validation, creation, atomic JSON writes, tree copies, and
recursive deletions operate on directory file descriptors opened component-by-
component from a verified root using ``O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC``.
"""

from __future__ import annotations

import errno
import os
import secrets
import stat
import sys
from pathlib import Path
from typing import Optional, Tuple

MAX_RECURSION_DEPTH: int = 64

_O_DIR_NOFOLLOW: int = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_O_DIR_ROOT: int = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


class SafeFilesystemError(RuntimeError):
    """Raised when a filesystem operation violates symlink, containment, or boundary safety."""


def _lstat_if_exists(path: Path) -> Optional[os.stat_result]:
    """Return os.lstat(path) or None if the path does not exist."""
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _validate_single_segment(name: str, label: str = "entry") -> None:
    """Verify ``name`` is a single safe path segment without traversal or separators."""
    if not isinstance(name, str) or not name or name in (".", ".."):
        raise SafeFilesystemError(f"Security violation: invalid {label} name '{name}'.")
    if "/" in name or "\\" in name or "\x00" in name:
        raise SafeFilesystemError(f"Security violation: unsafe path separator or null byte in {label} '{name}'.")


def _open_trusted_root_fd(abs_path: Path) -> Tuple[int, Path, Tuple[str, ...]]:
    """Open the trusted filesystem root descriptor and return (root_fd, base_path, rel_parts).

    Never blindly trusts ``TMPDIR`` / ``tempfile.gettempdir()`` or unvalidated ``HOME``
    ancestors. On POSIX/Linux every single path component from the filesystem anchor
    ``/`` down to ``abs_path`` is traversed individually with ``O_DIRECTORY | O_NOFOLLOW``.

    On macOS (``darwin``) only, immutable OS-level top-level aliases (``/tmp``, ``/var``,
    ``/etc`` -> ``/private/...``) are mapped to their real ``/private/...`` prefix while
    still traversing every component from ``/`` with ``O_NOFOLLOW``.
    """
    anchor_str = abs_path.anchor
    if not anchor_str:
        raise SafeFilesystemError(f"Security violation: non-absolute path '{abs_path}'.")

    parts = abs_path.parts[1:]
    if sys.platform == "darwin" and parts and parts[0] in ("tmp", "var", "etc"):
        parts = ("private",) + parts

    try:
        root_fd = os.open(anchor_str, _O_DIR_ROOT)
    except OSError as exc:
        raise SafeFilesystemError(f"Failed to open trusted root '{anchor_str}': {exc}") from exc

    root_st = os.fstat(root_fd)
    if not stat.S_ISDIR(root_st.st_mode):
        os.close(root_fd)
        raise SafeFilesystemError(f"Security violation: root '{anchor_str}' is not a directory.")

    return root_fd, Path(anchor_str), parts


def _classify_open_error(parent_fd: int, part: str, full_cur: Path, label: str, exc: OSError) -> SafeFilesystemError:
    """Convert an openat failure on a directory component into a precise SafeFilesystemError."""
    if exc.errno == errno.ELOOP:
        return SafeFilesystemError(f"Security violation: {label} component '{full_cur}' is a symbolic link.")
    if exc.errno == errno.ENOTDIR:
        try:
            st = os.stat(part, dir_fd=parent_fd, follow_symlinks=False)
            if stat.S_ISLNK(st.st_mode):
                return SafeFilesystemError(f"Security violation: {label} component '{full_cur}' is a symbolic link.")
        except OSError:
            pass
        return SafeFilesystemError(f"Security violation: {label} component '{full_cur}' is not a directory.")
    return SafeFilesystemError(f"Failed to open {label} component '{full_cur}': {exc}")


def open_child_dir_fd(
    parent_fd: int,
    name: str,
    *,
    create: bool = False,
    mode: int = 0o755,
    label: str = "directory",
    display_path: Optional[Path] = None,
) -> int:
    """Open (and optionally create) an immediate child directory relative to ``parent_fd``.

    Uses ``O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC`` so symlinks and non-directories are
    atomically rejected by the kernel.
    """
    _validate_single_segment(name, label=label)
    shown = display_path if display_path is not None else Path(name)

    try:
        return os.open(name, _O_DIR_NOFOLLOW, dir_fd=parent_fd)
    except FileNotFoundError:
        if not create:
            raise
    except OSError as exc:
        raise _classify_open_error(parent_fd, name, shown, label, exc) from exc

    # Component did not exist and create=True: create relative to pinned parent_fd
    try:
        os.mkdir(name, mode, dir_fd=parent_fd)
    except FileExistsError:
        pass
    except OSError as exc:
        raise SafeFilesystemError(f"Failed to create {label} component '{shown}': {exc}") from exc

    try:
        child_fd = os.open(name, _O_DIR_NOFOLLOW, dir_fd=parent_fd)
    except OSError as exc:
        raise _classify_open_error(parent_fd, name, shown, label, exc) from exc

    try:
        os.fchmod(child_fd, mode)
    except OSError:
        pass
    return child_fd


def open_validated_directory_fd(
    raw_dir: Path,
    *,
    create: bool = False,
    mode: int = 0o755,
    label: str = "directory",
) -> int:
    """Traverse from the trusted root to ``raw_dir`` component-by-component and return a pinned dir_fd.

    Rejects ``..`` components, null bytes, symlinked ancestors, symlinked targets, and
    non-directory components. When ``create=True``, missing directory components are
    created relative to the pinned parent descriptor and immediately opened with
    ``O_DIRECTORY | O_NOFOLLOW``.

    Raises:
        SafeFilesystemError: On any security violation or unexpected filesystem type.
        FileNotFoundError: When ``create=False`` and a component does not exist.
    """
    raw_path = Path(raw_dir)
    raw_str = str(raw_path)
    if "\x00" in raw_str:
        raise SafeFilesystemError(f"Security violation: {label} contains null byte.")
    if ".." in raw_path.parts:
        raise SafeFilesystemError(f"Security violation: {label} '{raw_path}' contains parent traversal '..'.")

    abs_dir = Path(os.path.abspath(raw_str))
    cur_fd, cur_path, rel_parts = _open_trusted_root_fd(abs_dir)
    try:
        for part in rel_parts:
            if not part or part == ".":
                continue
            cur_path = cur_path / part
            next_fd = open_child_dir_fd(
                cur_fd,
                part,
                create=create,
                mode=mode,
                label=label,
                display_path=cur_path,
            )
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def validate_directory_chain(
    raw_dir: Path,
    *,
    must_exist: bool = False,
    label: str = "directory",
) -> Tuple[bool, Optional[Path], str]:
    """Validate every existing path component from the trusted root down to ``raw_dir``.

    Uses descriptor-by-descriptor ``O_DIRECTORY | O_NOFOLLOW`` traversal. Does not create
    any directories and never leaves file descriptors open.
    """
    raw_path = Path(raw_dir)
    raw_str = str(raw_path)
    if "\x00" in raw_str:
        return False, None, f"Security violation: {label} contains null byte."
    if ".." in raw_path.parts:
        return False, None, f"Security violation: {label} '{raw_path}' contains parent traversal '..'."

    abs_dir = Path(os.path.abspath(raw_str))
    try:
        cur_fd, cur_path, rel_parts = _open_trusted_root_fd(abs_dir)
    except SafeFilesystemError as exc:
        return False, None, str(exc)

    try:
        for part in rel_parts:
            if not part or part == ".":
                continue
            cur_path = cur_path / part
            try:
                next_fd = open_child_dir_fd(
                    cur_fd,
                    part,
                    create=False,
                    label=label,
                    display_path=cur_path,
                )
            except FileNotFoundError:
                if must_exist:
                    return False, None, f"{label.capitalize()} '{raw_path}' does not exist."
                break
            except SafeFilesystemError as exc:
                return False, None, str(exc)
            os.close(cur_fd)
            cur_fd = next_fd
    finally:
        os.close(cur_fd)

    # Return canonical path constructed directly from validated components (no symlink resolution needed)
    return True, Path(abs_dir.anchor).joinpath(*rel_parts), ""


def ensure_validated_directory(
    raw_dir: Path,
    *,
    mode: int = 0o755,
    label: str = "directory",
) -> Tuple[bool, Optional[Path], str]:
    """Validate every component from the trusted root and create missing components via pinned dir_fd."""
    try:
        fd = open_validated_directory_fd(raw_dir, create=True, mode=mode, label=label)
    except SafeFilesystemError as exc:
        return False, None, str(exc)
    except OSError as exc:
        return False, None, f"Failed to ensure {label} '{raw_dir}': {exc}"
    os.close(fd)
    return validate_directory_chain(raw_dir, must_exist=True, label=label)


def rmtree_dir_fd(
    parent_fd: int,
    name: str,
    *,
    max_depth: int = MAX_RECURSION_DEPTH,
    _depth: int = 0,
) -> None:
    """Recursively remove a child directory pinned via ``parent_fd``.

    Guarantees:
    - Never follows symlinks (unlinks symlinks as symlinks).
    - Never crosses filesystem mount boundaries (checks ``st_dev``).
    - Enforces ``max_depth`` without leaking descriptors.
    - Never falls back to path-based deletion.
    """
    _validate_single_segment(name, label="directory")
    if _depth > max_depth:
        raise SafeFilesystemError(
            f"Security violation: maximum recursive deletion depth ({max_depth}) exceeded at '{name}'."
        )

    parent_st = os.fstat(parent_fd)
    st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise SafeFilesystemError(
            f"Refusing recursive removal of non-directory or symbolic link '{name}'."
        )
    if st.st_dev != parent_st.st_dev:
        raise SafeFilesystemError(
            f"Security violation: refusing to cross mount boundary into '{name}'."
        )

    try:
        child_fd = os.open(name, _O_DIR_NOFOLLOW, dir_fd=parent_fd)
    except OSError as exc:
        raise _classify_open_error(parent_fd, name, Path(name), "directory", exc) from exc

    try:
        child_st = os.fstat(child_fd)
        if child_st.st_dev != parent_st.st_dev:
            raise SafeFilesystemError(
                f"Security violation: refusing to cross mount boundary into '{name}'."
            )

        for entry_name in os.listdir(child_fd):
            entry_st = os.stat(entry_name, dir_fd=child_fd, follow_symlinks=False)
            if stat.S_ISDIR(entry_st.st_mode) and not stat.S_ISLNK(entry_st.st_mode):
                if entry_st.st_dev != child_st.st_dev:
                    raise SafeFilesystemError(
                        f"Security violation: refusing to cross mount boundary into '{entry_name}'."
                    )
                rmtree_dir_fd(child_fd, entry_name, max_depth=max_depth, _depth=_depth + 1)
            else:
                os.unlink(entry_name, dir_fd=child_fd)
    finally:
        os.close(child_fd)

    os.rmdir(name, dir_fd=parent_fd)


def copy_tree_dir_fd(
    src_dir_fd: int,
    dst_dir_fd: int,
    *,
    max_depth: int = MAX_RECURSION_DEPTH,
    _depth: int = 0,
) -> None:
    """Recursively copy regular files and subdirectories from ``src_dir_fd`` to ``dst_dir_fd``.

    Never follows symlinks on source or destination, enforces mount-boundary and depth
    limits, creates destination files with ``O_CREAT | O_EXCL | O_NOFOLLOW``, and applies
    sanitized permissions via ``os.fchmod()`` on open file descriptors.
    """
    if _depth > max_depth:
        raise SafeFilesystemError(
            f"Security violation: maximum directory copy depth ({max_depth}) exceeded."
        )

    src_root_st = os.fstat(src_dir_fd)
    for entry_name in sorted(os.listdir(src_dir_fd)):
        _validate_single_segment(entry_name, label="package entry")
        est = os.stat(entry_name, dir_fd=src_dir_fd, follow_symlinks=False)
        if stat.S_ISLNK(est.st_mode):
            raise SafeFilesystemError(
                f"Security violation: refusing to copy symbolic link '{entry_name}'."
            )
        if stat.S_ISDIR(est.st_mode):
            if est.st_dev != src_root_st.st_dev:
                raise SafeFilesystemError(
                    f"Security violation: refusing to cross mount boundary while copying '{entry_name}'."
                )
            src_sub_fd = open_child_dir_fd(src_dir_fd, entry_name, create=False, label="source directory")
            dst_sub_fd = -1
            try:
                dst_sub_fd = open_child_dir_fd(
                    dst_dir_fd, entry_name, create=True, mode=0o755, label="staging directory"
                )
                copy_tree_dir_fd(src_sub_fd, dst_sub_fd, max_depth=max_depth, _depth=_depth + 1)
            finally:
                if dst_sub_fd >= 0:
                    os.close(dst_sub_fd)
                os.close(src_sub_fd)
        elif stat.S_ISREG(est.st_mode):
            safe_mode = ((est.st_mode & 0o777) | 0o644) & 0o755
            src_open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            dst_open_flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            src_file_fd = os.open(entry_name, src_open_flags, dir_fd=src_dir_fd)
            dst_file_fd = -1
            try:
                src_file_st = os.fstat(src_file_fd)
                if not stat.S_ISREG(src_file_st.st_mode):
                    raise SafeFilesystemError(
                        f"Security violation: source entry '{entry_name}' is not a regular file."
                    )
                dst_file_fd = os.open(entry_name, dst_open_flags, safe_mode, dir_fd=dst_dir_fd)
                try:
                    while True:
                        chunk = os.read(src_file_fd, 65536)
                        if not chunk:
                            break
                        view = memoryview(chunk)
                        written = 0
                        while written < len(view):
                            n = os.write(dst_file_fd, view[written:])
                            if n <= 0:
                                raise OSError(f"Short write while copying '{entry_name}'.")
                            written += n
                    os.fchmod(dst_file_fd, safe_mode)
                except BaseException:
                    try:
                        os.unlink(entry_name, dir_fd=dst_dir_fd)
                    except OSError:
                        pass
                    raise
            finally:
                if dst_file_fd >= 0:
                    os.close(dst_file_fd)
                os.close(src_file_fd)
        else:
            raise SafeFilesystemError(
                f"Security violation: refusing to copy special file '{entry_name}'."
            )


def sanitize_permissions_dir_fd(
    dir_fd: int,
    *,
    root_mode: int = 0o755,
    max_depth: int = MAX_RECURSION_DEPTH,
    _depth: int = 0,
) -> None:
    """Normalize permissions recursively under a pinned ``dir_fd`` using ``os.fchmod()`` only.

    The top-level ``dir_fd`` receives ``root_mode`` (allowing staging roots to remain ``0o700``),
    while extracted child directories receive ``0o755`` and regular files have setuid/setgid/sticky
    bits stripped.
    """
    if _depth > max_depth:
        raise SafeFilesystemError(
            f"Security violation: maximum permission sanitization depth ({max_depth}) exceeded."
        )

    parent_st = os.fstat(dir_fd)
    try:
        os.fchmod(dir_fd, root_mode if _depth == 0 else 0o755)
    except OSError:
        pass

    for entry_name in os.listdir(dir_fd):
        est = os.stat(entry_name, dir_fd=dir_fd, follow_symlinks=False)
        if stat.S_ISLNK(est.st_mode):
            continue
        if stat.S_ISDIR(est.st_mode):
            if est.st_dev != parent_st.st_dev:
                continue
            sub_fd = os.open(entry_name, _O_DIR_NOFOLLOW, dir_fd=dir_fd)
            try:
                sanitize_permissions_dir_fd(
                    sub_fd, root_mode=0o755, max_depth=max_depth, _depth=_depth + 1
                )
            finally:
                os.close(sub_fd)
        elif stat.S_ISREG(est.st_mode):
            open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            try:
                file_fd = os.open(entry_name, open_flags, dir_fd=dir_fd)
            except OSError:
                continue
            try:
                fst = os.fstat(file_fd)
                if stat.S_ISREG(fst.st_mode):
                    safe_mode = ((fst.st_mode & 0o777) | 0o644) & 0o755
                    os.fchmod(file_fd, safe_mode)
            except OSError:
                pass
            finally:
                os.close(file_fd)


def atomic_write_json_dir_fd(
    dir_fd: int,
    filename: str,
    payload: str,
    *,
    overwrite: bool = True,
    display_dir: Optional[Path] = None,
) -> Tuple[bool, str]:
    """Write JSON atomically inside an already-pinned ``dir_fd`` without path-based reopens."""
    try:
        _validate_single_segment(filename, label="destination filename")
    except SafeFilesystemError as exc:
        return False, str(exc)

    shown = (display_dir / filename) if display_dir is not None else Path(filename)
    tmp_name = f".{filename}.{secrets.token_hex(8)}.tmp"
    created_tmp = False

    try:
        try:
            existing_st = os.stat(filename, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            existing_st = None

        if existing_st is not None:
            if stat.S_ISLNK(existing_st.st_mode):
                return False, f"Security violation: destination '{shown}' is a symbolic link."
            if not stat.S_ISREG(existing_st.st_mode):
                return False, f"Security violation: destination '{shown}' is not a regular file."
            if not overwrite:
                return False, f"File '{filename}' already exists."

        open_flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        tmp_fd = os.open(tmp_name, open_flags, 0o644, dir_fd=dir_fd)
        created_tmp = True
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
            try:
                os.fchmod(f.fileno(), 0o644)
            except OSError:
                pass

        # Re-verify destination via the SAME pinned dir_fd immediately before atomic replace
        try:
            post_st = os.stat(filename, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            post_st = None
        if post_st is not None:
            if stat.S_ISLNK(post_st.st_mode) or not stat.S_ISREG(post_st.st_mode):
                return False, f"Security violation: destination '{shown}' became unsafe before replace."
            if not overwrite:
                return False, f"File '{filename}' already exists."

        os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        created_tmp = False
        return True, ""
    finally:
        if created_tmp:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass


def read_regular_file_dir_fd(
    dir_fd: int,
    filename: str,
    *,
    max_bytes: Optional[int] = None,
) -> bytes:
    """Read a regular file inside a pinned ``dir_fd`` without following symlinks."""
    _validate_single_segment(filename, label="file")
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    file_fd = os.open(filename, open_flags, dir_fd=dir_fd)
    try:
        fst = os.fstat(file_fd)
        if not stat.S_ISREG(fst.st_mode):
            raise SafeFilesystemError(f"Security violation: '{filename}' is not a regular file.")
        if max_bytes is not None and fst.st_size > max_bytes:
            raise SafeFilesystemError(f"File '{filename}' exceeds maximum allowed size ({max_bytes} bytes).")
        chunks = []
        total = 0
        while True:
            chunk = os.read(file_fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise SafeFilesystemError(f"File '{filename}' exceeds maximum allowed size ({max_bytes} bytes).")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(file_fd)
