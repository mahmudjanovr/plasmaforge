"""Safe download, validation, extraction, and installation engine for KDE Global Themes.

Guarantees:
1. Strict archive path traversal protection (rejects absolute paths, '..', and escaping symlinks).
2. Archive checksum verification against provider manifest when available.
3. Package structure and metadata validation (metadata.json / metadata.desktop, contents/defaults).
4. Safe installation exclusively into per-user directory (~/.local/share/plasma/look-and-feel).
5. Cancellation and download progress reporting.
6. Safe cleanup of temporary staging files.
"""

from __future__ import annotations

import configparser
import errno
import hashlib
import json
import lzma
import os
import re
import secrets
import ssl
import stat
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple


from plasmaforge.core.safe_fs import (
    SafeFilesystemError,
    _lstat_if_exists,
    copy_tree_dir_fd,
    ensure_validated_directory,
    open_child_dir_fd,
    open_validated_directory_fd,
    read_regular_file_dir_fd,
    rmtree_dir_fd,
    sanitize_permissions_dir_fd,
    validate_directory_chain,
)


SAFE_PACKAGE_ID_PATTERN = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}\Z")
DEFAULT_USER_AGENT = "PlasmaForge/1.0 (KDE Global Theme Installer; Linux)"

# Conservative resource limits for theme archive downloads and extraction (Phase 11.2.2-A.5.1c.2)
MAX_DOWNLOAD_BYTES: int = 100 * 1024 * 1024          # 100 MiB max downloaded archive payload
MAX_DOWNLOAD_REDIRECTS: int = 5                      # Max HTTPS redirect hops permitted
MAX_DOWNLOAD_SECONDS: float = 300.0                  # Max total elapsed download deadline (seconds)
MAX_ARCHIVE_INPUT_BYTES: int = 100 * 1024 * 1024     # 100 MiB max local archive input file size
MAX_ARCHIVE_MEMBERS: int = 4096                      # Max total entries (files + directories) per archive
MAX_EXTRACTED_FILE_BYTES: int = 32 * 1024 * 1024     # 32 MiB max single extracted regular file
MAX_TOTAL_EXTRACTED_BYTES: int = 256 * 1024 * 1024   # 256 MiB max cumulative extracted bytes
MAX_COMPRESSION_RATIO: float = 100.0                 # Max expansion ratio (uncompressed / compressed)
COMPRESSION_RATIO_MIN_BYTES: int = 8 * 1024 * 1024   # 8 MiB floor before ratio check applies
MAX_ARCHIVE_PATH_LENGTH: int = 512                   # Max normalized archive member path length (chars)
MAX_ARCHIVE_COMPONENT_LENGTH: int = 255              # Max single path segment length (Linux NAME_MAX)
MAX_ARCHIVE_PATH_DEPTH: int = 32                     # Max directory nesting depth inside archive
MAX_METADATA_FILE_BYTES: int = 1 * 1024 * 1024       # 1 MiB max metadata.json / metadata.desktop read

_O_ARCHIVE_RDONLY: int = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_NONBLOCK", 0)
)
_EXTRACT_CHUNK_SIZE: int = 65536


@dataclass(frozen=True)
class ArchiveLimits:
    """Resource caps enforced on theme archive downloads and extraction."""

    max_download_bytes: int = MAX_DOWNLOAD_BYTES
    max_archive_input_bytes: int = MAX_ARCHIVE_INPUT_BYTES
    max_archive_members: int = MAX_ARCHIVE_MEMBERS
    max_extracted_file_bytes: int = MAX_EXTRACTED_FILE_BYTES
    max_total_extracted_bytes: int = MAX_TOTAL_EXTRACTED_BYTES
    max_compression_ratio: float = MAX_COMPRESSION_RATIO
    compression_ratio_min_bytes: int = COMPRESSION_RATIO_MIN_BYTES
    max_archive_path_length: int = MAX_ARCHIVE_PATH_LENGTH
    max_archive_component_length: int = MAX_ARCHIVE_COMPONENT_LENGTH
    max_archive_path_depth: int = MAX_ARCHIVE_PATH_DEPTH

    def __post_init__(self) -> None:
        for attr in (
            "max_download_bytes",
            "max_archive_input_bytes",
            "max_archive_members",
            "max_extracted_file_bytes",
            "max_total_extracted_bytes",
            "max_archive_path_length",
            "max_archive_component_length",
            "max_archive_path_depth",
        ):
            if getattr(self, attr) <= 0:
                raise ValueError(f"ArchiveLimits.{attr} must be positive.")
        if self.max_compression_ratio <= 0:
            raise ValueError("ArchiveLimits.max_compression_ratio must be positive.")
        if self.compression_ratio_min_bytes < 0:
            raise ValueError("ArchiveLimits.compression_ratio_min_bytes must be non-negative.")


def is_valid_package_id(package_id: str) -> bool:
    """Validate a KDE Look and Feel package ID against a strict allowlist.

    Rejects empty strings, '.', '..', IDs starting or ending with '.',
    traversal sequences ('..'), path separators, null bytes, and whitespace.
    """
    if not isinstance(package_id, str) or not package_id:
        return False
    if package_id in (".", "..") or package_id.startswith(".") or package_id.endswith("."):
        return False
    if ".." in package_id or "/" in package_id or "\\" in package_id or "\x00" in package_id:
        return False
    if any(ch.isspace() for ch in package_id):
        return False
    return bool(SAFE_PACKAGE_ID_PATTERN.match(package_id))


def _validate_directory_chain(
    raw_dir: Path, must_exist: bool = False, label: str = "directory"
) -> Tuple[bool, Optional[Path], str]:
    """Validate every path component from a trusted root down to raw_dir using O_DIRECTORY|O_NOFOLLOW."""
    return validate_directory_chain(raw_dir, must_exist=must_exist, label=label)


def _ensure_validated_directory(raw_dir: Path, label: str = "directory") -> Tuple[bool, Optional[Path], str]:
    """Validate every component from a trusted root and create missing components via pinned dir_fd."""
    return ensure_validated_directory(raw_dir, mode=0o755, label=label)


def _rmtree_dir_fd(parent_fd: int, name: str) -> None:
    """Recursively remove a child directory pinned via parent_fd without following symlinks or crossing mounts."""
    try:
        rmtree_dir_fd(parent_fd, name)
    except SafeFilesystemError as exc:
        raise ThemeSecurityViolationError(str(exc)) from exc


class ThemeInstallationError(RuntimeError):
    """Raised when theme validation or installation fails."""


class ThemeSecurityViolationError(ThemeInstallationError):
    """Raised when an archive contains path traversal or invalid targets."""


@dataclass(frozen=True)
class _ValidatedPackageMetadata:
    """Validated metadata returned by the single-source-of-truth FD package validator."""

    package_id: str
    name: str
    version: str
    author: str
    description: str


@dataclass
class InstalledThemeInfo:
    """Metadata for an installed KDE Look and Feel (Global Theme) package."""

    id: str
    name: str
    path: str
    version: str
    author: str
    description: str
    is_user_installed: bool
    components: Dict[str, str] = field(default_factory=dict)
    has_defaults: bool = False
    is_active: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class ThemePackageInspector:
    """Discovers and inspects installed KDE Look and Feel packages."""

    def __init__(self, user_dir: Optional[Path] = None, system_dirs: Optional[List[Path]] = None) -> None:
        xdg_data_home = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
        self.user_dir = user_dir or (xdg_data_home / "plasma" / "look-and-feel")

        xdg_data_dirs_raw = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
        xdg_dirs = [Path(p) for p in xdg_data_dirs_raw.split(":") if p.strip()]

        s_dirs: List[Path] = system_dirs or []
        if not s_dirs:
            for d in xdg_dirs:
                sd = d / "plasma" / "look-and-feel"
                if sd not in s_dirs:
                    s_dirs.append(sd)
            fallback_usr = Path("/usr/share/plasma/look-and-feel")
            if fallback_usr not in s_dirs:
                s_dirs.append(fallback_usr)
        self.system_dirs = s_dirs

    def get_search_directories(self) -> List[Tuple[Path, bool]]:
        """Return search directories as tuples of (Path, is_user)."""
        dirs: List[Tuple[Path, bool]] = []
        if self.user_dir:
            dirs.append((self.user_dir, True))
        for sd in self.system_dirs:
            dirs.append((sd, False))
        return dirs

    def list_installed_themes(self, active_id: str = "") -> List[InstalledThemeInfo]:
        """Discover all valid installed Look and Feel packages across user and system directories."""
        installed: List[InstalledThemeInfo] = []
        seen_ids: Set[str] = set()

        for search_dir, is_user in self.get_search_directories():
            sd_st = _lstat_if_exists(search_dir)
            if sd_st is None or stat.S_ISLNK(sd_st.st_mode) or not stat.S_ISDIR(sd_st.st_mode):
                continue

            for sub in sorted(search_dir.iterdir()):
                sub_st = _lstat_if_exists(sub)
                if sub_st is None or stat.S_ISLNK(sub_st.st_mode) or not stat.S_ISDIR(sub_st.st_mode):
                    continue
                if sub.name.startswith(".") or not is_valid_package_id(sub.name):
                    continue

                theme_id = sub.name
                if theme_id in seen_ids:
                    continue

                meta = self.inspect_package_directory(sub, is_user=is_user)
                if meta:
                    meta.is_active = bool(
                        active_id and (active_id.lower() == theme_id.lower() or active_id.lower() == meta.name.lower())
                    )
                    installed.append(meta)
                    seen_ids.add(theme_id)

        return installed

    def inspect_package_directory(self, pkg_dir: Path, is_user: bool = False) -> Optional[InstalledThemeInfo]:
        """Inspect a single Look and Feel package directory and parse its metadata and defaults."""
        pkg_st = _lstat_if_exists(pkg_dir)
        if pkg_st is None or stat.S_ISLNK(pkg_st.st_mode) or not stat.S_ISDIR(pkg_st.st_mode):
            return None

        theme_id = pkg_dir.name
        name = theme_id
        version = "1.0"
        author = "KDE Community"
        description = "Global Theme package"

        # Check metadata.json first (modern Plasma 6 standard)
        meta_json = pkg_dir / "metadata.json"
        meta_json_st = _lstat_if_exists(meta_json)
        if (
            meta_json_st is not None
            and not stat.S_ISLNK(meta_json_st.st_mode)
            and stat.S_ISREG(meta_json_st.st_mode)
            and meta_json_st.st_size <= MAX_METADATA_FILE_BYTES
        ):
            try:
                with open(meta_json, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    kplugin = data.get("KPlugin", {})
                    if isinstance(kplugin, dict):
                        name = kplugin.get("Name", name)
                        version = str(kplugin.get("Version", version))
                        description = kplugin.get("Description", description)
                        cand_id = kplugin.get("Id", theme_id)
                        if isinstance(cand_id, str) and is_valid_package_id(cand_id):
                            theme_id = cand_id
                        authors = kplugin.get("Authors", [])
                        if authors and isinstance(authors, list):
                            first = authors[0]
                            if isinstance(first, dict):
                                author = first.get("Name", author)
                            elif isinstance(first, str):
                                author = first
            except Exception:
                pass
        else:
            # Check metadata.desktop fallback (Plasma 5 legacy packages)
            meta_desk = pkg_dir / "metadata.desktop"
            meta_desk_st = _lstat_if_exists(meta_desk)
            if (
                meta_desk_st is not None
                and not stat.S_ISLNK(meta_desk_st.st_mode)
                and stat.S_ISREG(meta_desk_st.st_mode)
                and meta_desk_st.st_size <= MAX_METADATA_FILE_BYTES
            ):
                try:
                    cfg = configparser.ConfigParser(interpolation=None)
                    cfg.optionxform = str
                    cfg.read(meta_desk, encoding="utf-8")
                    sec = "Desktop Entry" if cfg.has_section("Desktop Entry") else cfg.sections()[0]
                    name = cfg.get(sec, "Name", fallback=name)
                    description = cfg.get(sec, "Comment", fallback=description)
                    author = cfg.get(sec, "X-KDE-PluginInfo-Author", fallback=author)
                    version = cfg.get(sec, "X-KDE-PluginInfo-Version", fallback=version)
                    cand_id = cfg.get(sec, "X-KDE-PluginInfo-Name", fallback=theme_id)
                    if is_valid_package_id(cand_id):
                        theme_id = cand_id
                except Exception:
                    pass

        # Parse contents/defaults without following symlinks and enforcing MAX_METADATA_FILE_BYTES
        components: Dict[str, str] = {}
        has_defaults = False
        contents_dir = pkg_dir / "contents"
        contents_st = _lstat_if_exists(contents_dir)
        if contents_st is not None and not stat.S_ISLNK(contents_st.st_mode) and stat.S_ISDIR(contents_st.st_mode):
            defaults_file = contents_dir / "defaults"
            defaults_st = _lstat_if_exists(defaults_file)
            if (
                defaults_st is not None
                and not stat.S_ISLNK(defaults_st.st_mode)
                and stat.S_ISREG(defaults_st.st_mode)
                and defaults_st.st_size <= MAX_METADATA_FILE_BYTES
            ):
                pkg_fd = -1
                contents_fd = -1
                try:
                    dir_flags = (
                        os.O_RDONLY
                        | getattr(os, "O_DIRECTORY", 0)
                        | getattr(os, "O_NOFOLLOW", 0)
                        | getattr(os, "O_CLOEXEC", 0)
                    )
                    pkg_fd = os.open(os.fspath(pkg_dir), dir_flags)
                    contents_fd = open_child_dir_fd(
                        pkg_fd, "contents", create=False, label="package contents directory"
                    )
                    def_fd_st = os.stat("defaults", dir_fd=contents_fd, follow_symlinks=False)
                    if (
                        not stat.S_ISLNK(def_fd_st.st_mode)
                        and stat.S_ISREG(def_fd_st.st_mode)
                        and def_fd_st.st_size <= MAX_METADATA_FILE_BYTES
                    ):
                        def_bytes = read_regular_file_dir_fd(
                            contents_fd, "defaults", max_bytes=MAX_METADATA_FILE_BYTES
                        )
                        has_defaults = True
                        cfg = configparser.ConfigParser(interpolation=None)
                        cfg.optionxform = str
                        cfg.read_string(def_bytes.decode("utf-8"))

                        for sec in cfg.sections():
                            for k, v in cfg.items(sec):
                                key_desc = f"[{sec}] {k}"
                                components[key_desc] = v

                                # Map to friendly component names
                                if "kdeglobals" in sec and k == "ColorScheme":
                                    components["Color Scheme"] = v
                                elif "kdeglobals" in sec and k == "widgetStyle":
                                    components["Widget Style"] = v
                                elif "kdeglobals" in sec and k == "Theme" and "Icons" in sec:
                                    components["Icon Theme"] = v
                                elif "plasmarc" in sec and k == "name" and "Theme" in sec:
                                    components["Plasma Desktop Theme"] = v
                                elif "kcminputrc" in sec and k == "cursorTheme":
                                    components["Cursor Theme"] = v
                                elif "Wallpaper" in sec and k == "Image":
                                    components["Wallpaper"] = v
                                elif "kwinrc" in sec and "kdecoration2" in sec and k == "theme":
                                    components["Window Decoration"] = v
                                elif "kwinrc" in sec and "WindowSwitcher" in sec:
                                    components["Window Switcher"] = v
                except Exception:
                    pass
                finally:
                    if contents_fd >= 0:
                        os.close(contents_fd)
                    if pkg_fd >= 0:
                        os.close(pkg_fd)

        return InstalledThemeInfo(
            id=theme_id,
            name=name,
            path=str(pkg_dir),
            version=version,
            author=author,
            description=description,
            is_user_installed=is_user,
            components=components,
            has_defaults=has_defaults,
        )


class _ArchivePathTracker:
    """Tracks normalized archive paths to reject duplicates and file/directory conflicts symmetrically."""

    def __init__(self, limits: ArchiveLimits) -> None:
        self.limits = limits
        self.seen_files: Set[Tuple[str, ...]] = set()
        self.seen_dirs: Set[Tuple[str, ...]] = set()
        self.implicit_dirs: Set[Tuple[str, ...]] = set()

    def register(self, rel_parts: Tuple[str, ...], *, is_dir: bool, raw_name: str) -> None:
        # Reject any entry whose ancestor prefix was previously declared as a regular file
        for i in range(1, len(rel_parts)):
            prefix = rel_parts[:i]
            if prefix in self.seen_files:
                raise ThemeSecurityViolationError(
                    f"Archive path conflict: entry '{raw_name}' uses regular file "
                    f"'{'/'.join(prefix)}' as a parent directory."
                )
            self.implicit_dirs.add(prefix)

        if is_dir:
            if rel_parts in self.seen_files:
                raise ThemeSecurityViolationError(
                    f"Archive path conflict: directory entry '{raw_name}' conflicts with existing regular file."
                )
            if rel_parts in self.seen_dirs:
                raise ThemeSecurityViolationError(
                    f"Duplicate archive directory entry detected: '{raw_name}'."
                )
            self.seen_dirs.add(rel_parts)
        else:
            if not rel_parts:
                raise ThemeSecurityViolationError(
                    f"Refusing to write regular file '{raw_name}' onto extraction root."
                )
            if rel_parts in self.seen_files:
                raise ThemeSecurityViolationError(
                    f"Duplicate archive file entry detected: '{raw_name}'."
                )
            if rel_parts in self.seen_dirs or rel_parts in self.implicit_dirs:
                raise ThemeSecurityViolationError(
                    f"Archive path conflict: regular file '{raw_name}' conflicts with directory path."
                )
            self.seen_files.add(rel_parts)


def validate_https_url(url: str) -> str:
    """Strictly validate that a download URL uses HTTPS with a valid hostname."""
    if not isinstance(url, str) or not url:
        raise ThemeSecurityViolationError("Invalid download URL: URL must be a non-empty string.")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url):
        raise ThemeSecurityViolationError(
            "Invalid download URL: whitespace and control characters are not allowed."
        )
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise ThemeSecurityViolationError(f"Malformed download URL: {exc}") from exc

    scheme = parsed.scheme.lower()
    if scheme != "https":
        raise ThemeSecurityViolationError(
            f"Unsupported download URL scheme '{parsed.scheme or '<empty>'}': only HTTPS URLs are allowed."
        )
    if not parsed.netloc:
        raise ThemeSecurityViolationError("Invalid download URL: missing network host.")
    if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise ThemeSecurityViolationError(
            "Invalid download URL: embedded userinfo credentials are not allowed."
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise ThemeSecurityViolationError(f"Invalid download URL port: {exc}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ThemeSecurityViolationError(f"Invalid download URL port: {port}.")

    hostname = parsed.hostname
    if not hostname or hostname.strip(".") == "":
        raise ThemeSecurityViolationError("Invalid download URL: missing valid hostname.")
    return url


class _StrictHTTPSRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler enforcing HTTPS-only destinations and a strict redirect hop cap."""

    def __init__(self, max_redirects: int = MAX_DOWNLOAD_REDIRECTS) -> None:
        if max_redirects < 0:
            raise ValueError("max_redirects must be non-negative.")
        self.max_redirects = max_redirects
        self.max_redirections = max_redirects
        self.max_repeats = max_redirects

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raw_parts = urllib.parse.urlsplit(newurl)
        resolved = newurl if raw_parts.scheme else urllib.parse.urljoin(req.full_url, newurl)
        validate_https_url(resolved)
        return super().redirect_request(req, fp, code, msg, headers, resolved)

    def http_error_302(self, req, fp, code, msg, headers):
        if "location" in headers:
            raw_newurl = headers["location"]
        elif "uri" in headers:
            raw_newurl = headers["uri"]
        else:
            return
        raw_newurl = str(raw_newurl).strip()
        if not raw_newurl:
            try:
                fp.close()
            except Exception:
                pass
            raise ThemeSecurityViolationError(
                f"Redirect response (HTTP {code}) provided an empty Location header."
            )

        hop_count = getattr(req, "_pf_redirect_count", 0) + 1
        if hop_count > self.max_redirects:
            try:
                fp.close()
            except Exception:
                pass
            raise ThemeSecurityViolationError(
                f"Download exceeded maximum allowed redirects ({self.max_redirects})."
            )

        try:
            raw_parts = urllib.parse.urlsplit(raw_newurl)
        except ValueError as exc:
            try:
                fp.close()
            except Exception:
                pass
            raise ThemeSecurityViolationError(f"Malformed redirect destination: {exc}") from exc

        if raw_parts.scheme:
            if raw_parts.scheme.lower() != "https":
                try:
                    fp.close()
                except Exception:
                    pass
                raise ThemeSecurityViolationError(
                    f"Redirect destination rejected: non-HTTPS scheme '{raw_parts.scheme}' is forbidden ('{raw_newurl}')."
                )
            resolved_url = raw_newurl
        else:
            resolved_url = urllib.parse.urljoin(req.full_url, raw_newurl)

        try:
            validate_https_url(resolved_url)
        except ThemeSecurityViolationError:
            try:
                fp.close()
            except Exception:
                pass
            raise

        new_req = self.redirect_request(req, fp, code, msg, headers, resolved_url)
        if new_req is None:
            return
        setattr(new_req, "_pf_redirect_count", hop_count)

        if hasattr(req, "redirect_dict"):
            visited = new_req.redirect_dict = req.redirect_dict
            if (
                visited.get(resolved_url, 0) >= self.max_repeats
                or len(visited) >= self.max_redirections
            ):
                try:
                    fp.close()
                except Exception:
                    pass
                raise ThemeSecurityViolationError(
                    f"Download exceeded maximum allowed redirects ({self.max_redirects})."
                )
        else:
            visited = new_req.redirect_dict = req.redirect_dict = {}
        visited[resolved_url] = visited.get(resolved_url, 0) + 1

        try:
            fp.read()
        except Exception:
            pass
        try:
            fp.close()
        except Exception:
            pass
        return self.parent.open(new_req, timeout=req.timeout)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


class _RejectUnsupportedSchemeHandler(urllib.request.BaseHandler):
    """Defense-in-depth handler rejecting any non-HTTPS URL scheme that reaches the opener."""

    def unknown_open(self, req: urllib.request.Request) -> Any:
        raise ThemeSecurityViolationError(
            f"Unsupported download URL scheme '{req.type}': only HTTPS URLs are allowed."
        )


class _HTTPSOnlyProxyHandler(urllib.request.ProxyHandler):
    """Narrow ProxyHandler resolving only the 'https' proxy without binding http_open/ftp_open.

    Because ThemeDownloader reuses a single OpenerDirector across downloads, environment
    proxy settings (https_proxy / HTTPS_PROXY / no_proxy / NO_PROXY) are queried on each
    HTTPS request unless an explicit proxies mapping is supplied at construction time.

    Python standard-library limitation:
        urllib.request.HTTPSHandler / http.client.HTTPSConnection.set_tunnel() always
        opens a plaintext TCP connection to the proxy endpoint and issues an HTTP CONNECT
        request before establishing end-to-end TLS with the origin server. Even when
        https_proxy is configured with an ``https://`` proxy URL, Python's stdlib urllib
        does NOT negotiate TLS-to-proxy tunneling (HTTPS-in-HTTPS).
    """

    def __init__(self, proxies: Optional[Dict[str, str]] = None) -> None:
        # Pass an empty dict to ProxyHandler.__init__ so http_open/ftp_open/etc. are NEVER bound.
        super().__init__(proxies={})
        self._explicit_https_proxy: Optional[str] = None
        self._use_explicit = proxies is not None
        if proxies is not None:
            raw = proxies.get("https") or proxies.get("HTTPS")
            if isinstance(raw, str) and raw.strip():
                self._explicit_https_proxy = raw.strip()

    def _get_https_proxy(self) -> Optional[str]:
        if self._use_explicit:
            return self._explicit_https_proxy
        env_proxies = urllib.request.getproxies()
        proxy_url = env_proxies.get("https")
        if isinstance(proxy_url, str) and proxy_url.strip():
            return proxy_url.strip()
        return None

    def https_open(self, req: urllib.request.Request) -> Any:
        if req.type.lower() != "https":
            raise ThemeSecurityViolationError(
                f"Unsupported download URL scheme '{req.type}': only HTTPS URLs are allowed."
            )
        https_proxy = self._get_https_proxy()
        if not https_proxy:
            return None
        proxy_type, _user, _password, hostport = urllib.request._parse_proxy(https_proxy)
        if proxy_type is not None and proxy_type.lower() not in ("http", "https"):
            raise ThemeSecurityViolationError(
                f"Unsupported HTTPS proxy scheme '{proxy_type}': only HTTP/HTTPS CONNECT proxies are supported."
            )
        if not hostport:
            raise ThemeSecurityViolationError("Invalid HTTPS proxy configuration: missing proxy host.")
        return self.proxy_open(req, https_proxy, "https")


def build_strict_https_opener(max_redirects: int = MAX_DOWNLOAD_REDIRECTS) -> urllib.request.OpenerDirector:
    """Build a restrictive urllib OpenerDirector permitting HTTPS only (no HTTP/FTP/File/Data handlers).

    Installs _HTTPSOnlyProxyHandler to honor https_proxy / HTTPS_PROXY / no_proxy / NO_PROXY
    for HTTPS requests while never binding http_open or ftp_open. Note that Python's stdlib
    urllib uses plaintext HTTP CONNECT to the proxy endpoint (TLS-to-proxy / HTTPS-in-HTTPS
    tunneling is not supported by stdlib urllib) and verifies origin TLS via
    ssl.create_default_context() inside the tunnel.
    """
    opener = urllib.request.OpenerDirector()
    opener.add_handler(_HTTPSOnlyProxyHandler())
    opener.add_handler(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    opener.add_handler(_StrictHTTPSRedirectHandler(max_redirects=max_redirects))
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    opener.add_handler(_RejectUnsupportedSchemeHandler())
    return opener


class ThemeDownloader:
    """Manages resilient HTTPS-only download with progress reporting, byte limits, deadline, and cancellation."""

    def __init__(
        self,
        timeout: float = 20.0,
        user_agent: str = DEFAULT_USER_AGENT,
        max_download_bytes: int = MAX_DOWNLOAD_BYTES,
        max_download_seconds: float = MAX_DOWNLOAD_SECONDS,
        max_redirects: int = MAX_DOWNLOAD_REDIRECTS,
        opener: Optional[urllib.request.OpenerDirector] = None,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive.")
        if max_download_bytes <= 0:
            raise ValueError("max_download_bytes must be positive.")
        if max_download_seconds <= 0:
            raise ValueError("max_download_seconds must be positive.")
        if max_redirects < 0:
            raise ValueError("max_redirects must be non-negative.")
        self.timeout = timeout
        self.user_agent = user_agent
        self.max_download_bytes = max_download_bytes
        self.max_download_seconds = max_download_seconds
        self.max_redirects = max_redirects
        self._opener: urllib.request.OpenerDirector = (
            opener if opener is not None else build_strict_https_opener(max_redirects=max_redirects)
        )
        self._cancelled = False

    def cancel(self) -> None:
        """Signal ongoing download to cancel immediately."""
        self._cancelled = True

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled

    def download_to_dir_fd(
        self,
        url: str,
        parent_fd: int,
        filename: str,
        expected_md5: str = "",
        progress_callback: Optional[Callable[[int, int, float, str], None]] = None,
        max_bytes: Optional[int] = None,
        display_target: str = "",
    ) -> bool:
        """Download HTTPS URL stream into a single filename under an already-pinned directory descriptor."""
        self._cancelled = False
        # Strictly validate HTTPS URL BEFORE any network or filesystem operation
        validate_https_url(url)

        if not filename or filename in (".", "..") or "/" in filename or "\\" in filename or "\x00" in filename:
            raise ThemeSecurityViolationError(f"Unsafe download target filename '{filename}'.")

        byte_limit = self.max_download_bytes if max_bytes is None else max_bytes
        if byte_limit <= 0:
            raise ValueError("max_bytes must be positive.")

        target_label = display_target or filename
        req = urllib.request.Request(
            url,
            headers={"User-Agent": self.user_agent},
        )

        md5_hasher = hashlib.md5() if expected_md5 else None
        bytes_received = 0
        total_bytes = 0
        deadline = time.monotonic() + self.max_download_seconds

        def _cleanup_target() -> None:
            try:
                st = os.stat(filename, dir_fd=parent_fd, follow_symlinks=False)
                if stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                    os.unlink(filename, dir_fd=parent_fd)
            except OSError:
                pass

        try:
            existing_st = os.stat(filename, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            existing_st = None
        if existing_st is not None:
            if stat.S_ISLNK(existing_st.st_mode):
                raise ThemeSecurityViolationError(
                    f"Security violation: download target '{target_label}' is a symbolic link."
                )
            if not stat.S_ISREG(existing_st.st_mode):
                raise ThemeSecurityViolationError(
                    f"Security violation: download target '{target_label}' is not a regular file."
                )

        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                status_code = resp.getcode()
                if status_code != 200:
                    raise ThemeInstallationError(f"Download failed with HTTP status {status_code}")

                if time.monotonic() > deadline:
                    raise ThemeInstallationError(
                        f"Download timed out: exceeded maximum total download time ({self.max_download_seconds:.1f}s)."
                    )

                content_len = resp.headers.get("Content-Length")
                if content_len:
                    try:
                        total_bytes = int(content_len)
                    except ValueError:
                        total_bytes = 0
                    if total_bytes < 0:
                        total_bytes = 0
                    if total_bytes > byte_limit:
                        raise ThemeSecurityViolationError(
                            f"Download size ({total_bytes} bytes) exceeds maximum allowed limit "
                            f"({byte_limit} bytes)."
                        )

                open_flags = (
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_TRUNC
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_CLOEXEC", 0)
                )
                out_fd = os.open(filename, open_flags, 0o600, dir_fd=parent_fd)
                with os.fdopen(out_fd, "wb") as out_file:
                    chunk_size = 32768  # 32 KB chunks
                    while True:
                        if self._cancelled:
                            out_file.close()
                            _cleanup_target()
                            raise ThemeInstallationError("Download cancelled by user.")

                        if time.monotonic() > deadline:
                            out_file.close()
                            _cleanup_target()
                            raise ThemeInstallationError(
                                f"Download timed out: exceeded maximum total download time "
                                f"({self.max_download_seconds:.1f}s)."
                            )

                        chunk = resp.read(chunk_size)
                        if not chunk:
                            break

                        if time.monotonic() > deadline:
                            out_file.close()
                            _cleanup_target()
                            raise ThemeInstallationError(
                                f"Download timed out: exceeded maximum total download time "
                                f"({self.max_download_seconds:.1f}s)."
                            )

                        # Enforce byte cap BEFORE writing any bytes beyond the limit
                        if bytes_received + len(chunk) > byte_limit:
                            out_file.close()
                            _cleanup_target()
                            raise ThemeSecurityViolationError(
                                f"Download exceeded maximum allowed size limit ({byte_limit} bytes)."
                            )

                        out_file.write(chunk)
                        bytes_received += len(chunk)
                        if md5_hasher:
                            md5_hasher.update(chunk)

                        if progress_callback:
                            percent = (bytes_received / total_bytes * 100.0) if total_bytes > 0 else 0.0
                            progress_callback(
                                bytes_received,
                                total_bytes,
                                percent,
                                f"Downloading: {bytes_received // 1024} KB"
                                + (f" / {total_bytes // 1024} KB" if total_bytes > 0 else ""),
                            )
        except urllib.error.HTTPError as e:
            _cleanup_target()
            raise ThemeInstallationError(f"Download failed with HTTP status {e.code}: {e.reason}") from e
        except urllib.error.URLError as e:
            _cleanup_target()
            raise ThemeInstallationError(f"Network error during download: {e.reason}") from e
        except ThemeInstallationError:
            _cleanup_target()
            raise
        except Exception as e:
            _cleanup_target()
            raise ThemeInstallationError(f"Failed to complete download: {e}") from e

        # Check MD5 if provided
        if expected_md5 and md5_hasher:
            actual_md5 = md5_hasher.hexdigest().lower()
            if actual_md5 != expected_md5.lower().strip():
                _cleanup_target()
                raise ThemeInstallationError(
                    f"Integrity check failed: MD5 mismatch (expected {expected_md5}, got {actual_md5})"
                )

        return True

    def download_to_file(
        self,
        url: str,
        target_path: Path,
        expected_md5: str = "",
        progress_callback: Optional[Callable[[int, int, float, str], None]] = None,
        max_bytes: Optional[int] = None,
    ) -> bool:
        """Download HTTPS URL stream to target_path using a pinned directory descriptor."""
        # Reject invalid/non-HTTPS URLs before any filesystem operation
        validate_https_url(url)

        target_path = Path(target_path)
        filename = target_path.name
        if not filename or filename in (".", "..") or "/" in filename or "\\" in filename or "\x00" in filename:
            raise ThemeSecurityViolationError(f"Unsafe download target filename '{filename}'.")

        try:
            parent_fd = open_validated_directory_fd(
                target_path.parent, create=True, mode=0o755, label="download directory"
            )
        except SafeFilesystemError as e:
            raise ThemeSecurityViolationError(str(e)) from e

        try:
            return self.download_to_dir_fd(
                url=url,
                parent_fd=parent_fd,
                filename=filename,
                expected_md5=expected_md5,
                progress_callback=progress_callback,
                max_bytes=max_bytes,
                display_target=str(target_path),
            )
        finally:
            os.close(parent_fd)


class ThemeInstaller:
    """Safe validator and installer for KDE Global Theme packages."""

    def __init__(
        self,
        user_install_dir: Optional[Path] = None,
        downloader: Optional[ThemeDownloader] = None,
        inspector: Optional[ThemePackageInspector] = None,
        safe_mode: Optional[bool] = None,
        limits: Optional[ArchiveLimits] = None,
    ) -> None:
        xdg_data_home = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
        self.user_install_dir = user_install_dir or (xdg_data_home / "plasma" / "look-and-feel")
        self.limits = limits or ArchiveLimits()
        self.downloader = downloader or ThemeDownloader(max_download_bytes=self.limits.max_download_bytes)
        self.inspector = inspector or ThemePackageInspector(user_dir=self.user_install_dir)
        self.safe_mode = safe_mode

    def _is_safe_mode_blocked(self) -> bool:
        if self.safe_mode is not None:
            return bool(self.safe_mode)
        from plasmaforge.core.config import get_config
        return bool(get_config().safe_mode)

    def _validate_install_root(self, must_exist: bool = False) -> Tuple[bool, Optional[Path], str]:
        """Verify every component of user_install_dir from a trusted base contains no symlinks."""
        return _validate_directory_chain(
            self.user_install_dir, must_exist=must_exist, label="install directory"
        )

    def _resolve_safe_theme_target(
        self, theme_id: str, must_exist: bool = False
    ) -> Tuple[bool, Optional[Path], Optional[os.stat_result], str]:
        """Validate theme_id and verify target is an immediate non-symlink child of user_install_dir."""
        if not is_valid_package_id(theme_id):
            return False, None, None, f"Invalid theme package identifier: '{theme_id}'"

        ok_root, resolved_root, root_err = self._validate_install_root(must_exist=must_exist)
        if not ok_root or resolved_root is None:
            return False, None, None, root_err

        target_dir = self.user_install_dir / theme_id
        target_st = _lstat_if_exists(target_dir)
        if target_st is not None:
            if stat.S_ISLNK(target_st.st_mode):
                return (
                    False,
                    None,
                    None,
                    f"Security violation: theme path '{target_dir}' is a symbolic link.",
                )
            if not stat.S_ISDIR(target_st.st_mode):
                return (
                    False,
                    None,
                    None,
                    f"Security violation: theme path '{target_dir}' is not a directory.",
                )

        try:
            resolved_target = target_dir.resolve()
        except OSError as e:
            return False, None, None, f"Failed to resolve target theme path: {e}"

        # Explicitly reject the installation root itself and require immediate-child containment
        if (
            resolved_target == resolved_root
            or resolved_target.parent != resolved_root
            or resolved_target.name != theme_id
            or not resolved_target.is_relative_to(resolved_root)
        ):
            return (
                False,
                None,
                None,
                f"Security violation: theme path for '{theme_id}' is not an immediate child of '{self.user_install_dir}'.",
            )

        if must_exist and target_st is None:
            return (
                False,
                None,
                None,
                f"Theme '{theme_id}' is not installed in user look-and-feel directory.",
            )

        return True, target_dir, target_st, ""

    def _open_archive_input_fd(
        self,
        archive_path: Path,
        *,
        dir_fd: Optional[int] = None,
        display_name: Optional[str] = None,
    ) -> Tuple[int, int]:
        """Open an archive input ONCE with O_RDONLY|O_NOFOLLOW|O_CLOEXEC|O_NONBLOCK and verify regular file + size.

        For user-selected paths (dir_fd is None), symlinked ancestor directories are permitted
        while the final archive component itself MUST NOT be a symlink and MUST be a regular file.
        Using O_NONBLOCK prevents blocking indefinitely if the input path is a FIFO.
        """
        archive_path = Path(archive_path)
        label = display_name or str(archive_path)
        short_name = display_name or archive_path.name

        try:
            if dir_fd is None:
                fd = os.open(os.fspath(archive_path), _O_ARCHIVE_RDONLY)
            else:
                fd = os.open(os.fspath(archive_path), _O_ARCHIVE_RDONLY, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ThemeSecurityViolationError(
                    f"Security violation: archive path '{label}' is a symbolic link."
                ) from exc
            if exc.errno == errno.EISDIR:
                raise ThemeSecurityViolationError(
                    f"Security violation: archive path '{label}' is a directory, not a regular file."
                ) from exc
            if exc.errno == errno.ENXIO:
                raise ThemeSecurityViolationError(
                    f"Security violation: archive path '{label}' is not a regular file."
                ) from exc
            if exc.errno == errno.ENOENT:
                raise ThemeInstallationError(f"Archive file does not exist: '{label}'.") from exc
            raise ThemeInstallationError(f"Failed to open archive '{label}': {exc}") from exc

        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ThemeSecurityViolationError(
                    f"Security violation: archive '{label}' is not a regular file."
                )
            if st.st_size > self.limits.max_archive_input_bytes:
                raise ThemeSecurityViolationError(
                    f"Archive size ({st.st_size} bytes) exceeds maximum allowed limit "
                    f"({self.limits.max_archive_input_bytes} bytes)."
                )
            if st.st_size == 0:
                raise ThemeInstallationError(
                    f"Unsupported or corrupted archive format: '{short_name}'."
                )
            return fd, st.st_size
        except BaseException:
            os.close(fd)
            raise

    def _normalize_archive_member_path(self, member_name: str) -> Tuple[str, ...]:
        """Validate and normalize an archive member path into clean relative components."""
        if not isinstance(member_name, str) or not member_name or not member_name.strip():
            raise ThemeSecurityViolationError("Empty archive entry name encountered.")

        if "\x00" in member_name:
            raise ThemeSecurityViolationError(
                f"Path traversal detected: null byte in archive entry '{member_name}'."
            )

        # Reject absolute paths and Windows/backslash paths
        if member_name.startswith("/") or member_name.startswith("\\") or "\\" in member_name:
            if member_name.startswith("/") or member_name.startswith("\\"):
                raise ThemeSecurityViolationError(
                    f"Path traversal detected: absolute path '{member_name}' is forbidden."
                )
            raise ThemeSecurityViolationError(
                f"Path traversal detected: backslash path '{member_name}' is forbidden."
            )

        raw_parts = member_name.split("/")
        # Reject drive-letter style prefixes (e.g. C:foo)
        if raw_parts and ":" in raw_parts[0] and len(raw_parts[0]) >= 2 and raw_parts[0][1] == ":":
            raise ThemeSecurityViolationError(
                f"Path traversal detected: absolute path '{member_name}' is forbidden."
            )

        clean_parts: List[str] = []
        for part in raw_parts:
            if part == "" or part == ".":
                continue
            if part == "..":
                raise ThemeSecurityViolationError(
                    f"Path traversal detected: entry '{member_name}' contains parent directory '..'."
                )
            if len(part) > self.limits.max_archive_component_length:
                raise ThemeSecurityViolationError(
                    f"Archive entry component exceeds maximum length "
                    f"({self.limits.max_archive_component_length}): '{member_name}'."
                )
            clean_parts.append(part)

        if len(clean_parts) > self.limits.max_archive_path_depth:
            raise ThemeSecurityViolationError(
                f"Archive entry exceeds maximum path depth ({self.limits.max_archive_path_depth}): '{member_name}'."
            )

        normalized = "/".join(clean_parts)
        if len(normalized) > self.limits.max_archive_path_length:
            raise ThemeSecurityViolationError(
                f"Archive entry exceeds maximum path length ({self.limits.max_archive_path_length}): '{member_name}'."
            )

        return tuple(clean_parts)

    def validate_archive_member(self, member_name: str, dest_dir: Path) -> Tuple[str, ...]:
        """Ensure an archive member path is strictly safe against path traversal and return relative parts."""
        clean_parts = self._normalize_archive_member_path(member_name)

        # Check resolved target path stays within dest_dir
        dest_resolved = dest_dir.resolve()
        candidate = dest_resolved.joinpath(*clean_parts) if clean_parts else dest_resolved
        target_resolved = candidate.resolve()
        try:
            target_resolved.relative_to(dest_resolved)
        except ValueError:
            raise ThemeSecurityViolationError(
                f"Path traversal detected: entry '{member_name}' resolves outside extraction root."
            )

        return clean_parts

    def _check_compression_ratio(
        self,
        *,
        uncompressed: int,
        compressed: int,
        label: str,
    ) -> None:
        """Reject suspicious expansion ratios once extracted volume meets the configured minimum floor."""
        if uncompressed <= 0:
            return
        min_bytes = self.limits.compression_ratio_min_bytes
        if min_bytes > 0 and uncompressed < min_bytes:
            return
        if compressed <= 0:
            raise ThemeSecurityViolationError(
                f"Suspicious compression ratio detected in {label}: "
                f"{uncompressed} uncompressed bytes from {compressed} compressed bytes."
            )
        ratio = uncompressed / compressed
        if ratio > self.limits.max_compression_ratio:
            raise ThemeSecurityViolationError(
                f"Suspicious compression ratio detected in {label}: "
                f"{ratio:.1f}x exceeds maximum allowed {self.limits.max_compression_ratio:.1f}x."
            )

    def _open_safe_extract_subdir_fd(self, extract_root_fd: int, rel_parts: Tuple[str, ...]) -> int:
        """Traverse/create subdirectories component-by-component from pinned extract_root_fd.

        Always returns a newly owned directory descriptor that the caller must close.
        """
        cur_fd = os.dup(extract_root_fd)
        try:
            for part in rel_parts:
                try:
                    next_fd = open_child_dir_fd(
                        cur_fd, part, create=True, mode=0o755, label="extraction path"
                    )
                except SafeFilesystemError as exc:
                    raise ThemeSecurityViolationError(str(exc)) from exc
                os.close(cur_fd)
                cur_fd = next_fd
            return cur_fd
        except BaseException:
            os.close(cur_fd)
            raise

    def _extract_regular_file_safe_fd(
        self,
        extract_root_fd: int,
        rel_parts: Tuple[str, ...],
        src_stream: Any,
        mode: int,
        *,
        running_total: int = 0,
        archive_size: int = 0,
        member_compressed_size: Optional[int] = None,
        member_name: str = "",
    ) -> int:
        """Write a single regular archive file via pinned dir_fd + O_EXCL|O_NOFOLLOW + bounded streaming."""
        if not rel_parts:
            raise ThemeSecurityViolationError("Refusing to write regular file onto extraction root.")

        parent_fd = self._open_safe_extract_subdir_fd(extract_root_fd, rel_parts[:-1])
        fname = rel_parts[-1]
        entry_label = member_name or "/".join(rel_parts)
        try:
            try:
                dest_st = os.stat(fname, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                dest_st = None
            if dest_st is not None:
                if stat.S_ISLNK(dest_st.st_mode):
                    raise ThemeSecurityViolationError(
                        f"Security violation: destination '{entry_label}' is a symbolic link."
                    )
                if stat.S_ISDIR(dest_st.st_mode):
                    raise ThemeSecurityViolationError(
                        f"Archive path conflict: destination '{entry_label}' is an existing directory."
                    )
                raise ThemeSecurityViolationError(
                    f"Duplicate archive file entry detected: '{entry_label}' already exists."
                )

            safe_mode = ((mode & 0o777) | 0o644) & 0o755
            open_flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            try:
                file_fd = os.open(fname, open_flags, safe_mode, dir_fd=parent_fd)
            except FileExistsError as exc:
                raise ThemeSecurityViolationError(
                    f"Duplicate or conflicting archive entry detected: '{entry_label}' already exists."
                ) from exc

            written = 0
            try:
                with os.fdopen(file_fd, "wb") as out_f:
                    while True:
                        chunk = src_stream.read(_EXTRACT_CHUNK_SIZE)
                        if not chunk:
                            break
                        next_written = written + len(chunk)
                        if next_written > self.limits.max_extracted_file_bytes:
                            raise ThemeSecurityViolationError(
                                f"Archive entry '{entry_label}' exceeds maximum extracted file size "
                                f"({self.limits.max_extracted_file_bytes} bytes)."
                            )
                        next_total = running_total + next_written
                        if next_total > self.limits.max_total_extracted_bytes:
                            raise ThemeSecurityViolationError(
                                f"Archive exceeds maximum total extracted size "
                                f"({self.limits.max_total_extracted_bytes} bytes)."
                            )
                        if member_compressed_size is not None:
                            self._check_compression_ratio(
                                uncompressed=next_written,
                                compressed=member_compressed_size,
                                label=f"archive entry '{entry_label}'",
                            )
                        if archive_size > 0:
                            self._check_compression_ratio(
                                uncompressed=next_total,
                                compressed=archive_size,
                                label="archive",
                            )
                        out_f.write(chunk)
                        written = next_written
                    out_f.flush()
                    os.fchmod(out_f.fileno(), safe_mode)
                return written
            except BaseException:
                try:
                    os.unlink(fname, dir_fd=parent_fd)
                except OSError:
                    pass
                raise
        finally:
            os.close(parent_fd)

    def _cleanup_extraction_contents_fd(self, extract_root_fd: int) -> None:
        """Clean only the contents inside an already-pinned extraction root descriptor."""
        for entry_name in os.listdir(extract_root_fd):
            try:
                st = os.stat(entry_name, dir_fd=extract_root_fd, follow_symlinks=False)
                if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                    _rmtree_dir_fd(extract_root_fd, entry_name)
                else:
                    os.unlink(entry_name, dir_fd=extract_root_fd)
            except (OSError, ThemeSecurityViolationError):
                pass

    def _validate_tar_member_type(self, member: tarfile.TarInfo) -> None:
        """Strict allowlist: accept ONLY REGTYPE, AREGTYPE, and DIRTYPE tar members."""
        if member.issym():
            raise ThemeSecurityViolationError(
                f"Forbidden symbolic link '{member.name}' -> '{member.linkname}' in archive."
            )
        if member.islnk():
            raise ThemeSecurityViolationError(
                f"Forbidden hard link '{member.name}' -> '{member.linkname}' in archive."
            )
        if member.isfifo() or member.ischr() or member.isblk() or member.isdev():
            raise ThemeSecurityViolationError(
                f"Forbidden special device or FIFO entry '{member.name}' in archive."
            )
        if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
            raise ThemeSecurityViolationError(
                f"Forbidden unsupported archive entry type ({member.type!r}) for '{member.name}'."
            )

    def _validate_tar_member(
        self,
        member: tarfile.TarInfo,
        *,
        tracker: _ArchivePathTracker,
        member_count: int,
        declared_total: int,
        archive_size: int,
    ) -> Tuple[Tuple[str, ...], bool, int]:
        """Centralized TAR member validation executed immediately before extracting each entry."""
        if member_count > self.limits.max_archive_members:
            raise ThemeSecurityViolationError(
                f"Archive member count exceeds maximum allowed limit "
                f"({self.limits.max_archive_members})."
            )
        self._validate_tar_member_type(member)
        is_dir = member.type == tarfile.DIRTYPE
        rel_parts = self._normalize_archive_member_path(member.name)
        tracker.register(rel_parts, is_dir=is_dir, raw_name=member.name)

        if is_dir:
            if member.size != 0:
                raise ThemeSecurityViolationError(
                    f"Archive directory entry '{member.name}' has non-zero size ({member.size})."
                )
        else:
            if member.size < 0:
                raise ThemeSecurityViolationError(
                    f"Archive entry '{member.name}' has invalid negative size."
                )
            if member.size > self.limits.max_extracted_file_bytes:
                raise ThemeSecurityViolationError(
                    f"Archive entry '{member.name}' size ({member.size} bytes) exceeds "
                    f"maximum extracted file size ({self.limits.max_extracted_file_bytes} bytes)."
                )
            declared_total += member.size
            if declared_total > self.limits.max_total_extracted_bytes:
                raise ThemeSecurityViolationError(
                    f"Archive total declared size ({declared_total} bytes) exceeds "
                    f"maximum total extracted size ({self.limits.max_total_extracted_bytes} bytes)."
                )
            self._check_compression_ratio(
                uncompressed=declared_total,
                compressed=archive_size,
                label="archive",
            )
        return rel_parts, is_dir, declared_total

    def _extract_tar_stream_to_fd(
        self,
        archive_file: Any,
        archive_size: int,
        extract_root_fd: int,
        *,
        archive_display_name: str,
    ) -> None:
        """One-pass bounded TAR extraction from an already-opened archive stream into isolated staging.

        Iterates once with tar.next() + tar.members.clear() (O(1) header memory) so there is no
        between-pass archive mutation window. Every member is strictly validated (allowlisted types,
        normalized paths, duplicate/conflict tracking, declared and streamed byte/ratio limits)
        before writing into the descriptor-pinned extraction directory. Any failure cleans the
        entire extraction directory via _extract_archive_stream_to_fd().
        """
        try:
            archive_file.seek(0)
            with tarfile.open(fileobj=archive_file, mode="r:*") as tar:
                tracker = _ArchivePathTracker(self.limits)
                member_count = 0
                declared_total = 0
                actual_total = 0
                while True:
                    member = tar.next()
                    if member is None:
                        break
                    tar.members.clear()
                    member_count += 1
                    rel_parts, is_dir, declared_total = self._validate_tar_member(
                        member,
                        tracker=tracker,
                        member_count=member_count,
                        declared_total=declared_total,
                        archive_size=archive_size,
                    )
                    if is_dir:
                        if rel_parts:
                            sub_fd = self._open_safe_extract_subdir_fd(extract_root_fd, rel_parts)
                            os.close(sub_fd)
                    else:
                        src_stream = tar.extractfile(member)
                        if src_stream is None:
                            raise ThemeInstallationError(
                                f"Could not read regular file '{member.name}' from archive."
                            )
                        with src_stream:
                            written = self._extract_regular_file_safe_fd(
                                extract_root_fd,
                                rel_parts,
                                src_stream,
                                member.mode,
                                running_total=actual_total,
                                archive_size=archive_size,
                                member_compressed_size=None,
                                member_name=member.name,
                            )
                            if written != member.size:
                                raise ThemeInstallationError(
                                    f"Truncated archive entry '{member.name}': "
                                    f"expected {member.size} bytes, got {written}."
                                )
                            actual_total += written
        except ThemeInstallationError:
            raise
        except (tarfile.TarError, EOFError, zlib.error, lzma.LZMAError, OSError, ValueError) as exc:
            raise ThemeInstallationError(
                f"Unsupported or corrupted archive format: '{archive_display_name}': {exc}"
            ) from exc

    def _extract_zip_stream_to_fd(
        self,
        archive_file: Any,
        archive_size: int,
        extract_root_fd: int,
        *,
        archive_display_name: str,
    ) -> None:
        """Two-pass bounded ZIP extraction from an already-opened archive stream."""
        try:
            archive_file.seek(0)
            with zipfile.ZipFile(archive_file, "r") as zf:
                infos = zf.infolist()
                if len(infos) > self.limits.max_archive_members:
                    raise ThemeSecurityViolationError(
                        f"Archive member count ({len(infos)}) exceeds maximum allowed limit "
                        f"({self.limits.max_archive_members})."
                    )

                tracker = _ArchivePathTracker(self.limits)
                declared_total = 0
                validated_entries: List[Tuple[zipfile.ZipInfo, Tuple[str, ...], bool, int]] = []

                # Pass 1: validate all metadata, encryption, compression, types, paths, duplicates/conflicts,
                # and declared bounds BEFORE creating or writing any filesystem entry.
                for info in infos:
                    if info.flag_bits & 0x1:
                        raise ThemeSecurityViolationError(
                            f"Forbidden encrypted entry '{info.filename}' in zip archive."
                        )
                    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                        raise ThemeSecurityViolationError(
                            f"Unsupported compression method ({info.compress_type}) for entry "
                            f"'{info.filename}' in zip archive."
                        )

                    unix_mode = info.external_attr >> 16
                    file_type = stat.S_IFMT(unix_mode)
                    if stat.S_ISLNK(unix_mode):
                        raise ThemeSecurityViolationError(
                            f"Forbidden symbolic link '{info.filename}' in zip archive."
                        )
                    if (
                        stat.S_ISFIFO(unix_mode)
                        or stat.S_ISCHR(unix_mode)
                        or stat.S_ISBLK(unix_mode)
                        or stat.S_ISSOCK(unix_mode)
                    ):
                        raise ThemeSecurityViolationError(
                            f"Forbidden special device or FIFO entry '{info.filename}' in zip archive."
                        )
                    if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
                        raise ThemeSecurityViolationError(
                            f"Forbidden unsupported archive entry type for '{info.filename}'."
                        )

                    # Reject contradictory directory / regular-file attributes before any FS mutation
                    if info.is_dir():
                        if file_type not in (0, stat.S_IFDIR):
                            raise ThemeSecurityViolationError(
                                f"Contradictory archive metadata: directory entry '{info.filename}' "
                                f"has non-directory file type."
                            )
                        if info.file_size != 0:
                            raise ThemeSecurityViolationError(
                                f"Contradictory archive metadata: directory entry '{info.filename}' "
                                f"has non-zero size ({info.file_size})."
                            )
                        if info.compress_type == zipfile.ZIP_STORED and info.compress_size != 0:
                            raise ThemeSecurityViolationError(
                                f"Contradictory archive metadata: directory entry '{info.filename}' "
                                f"has non-zero stored payload."
                            )
                        if info.compress_type == zipfile.ZIP_DEFLATED and info.compress_size > 2:
                            raise ThemeSecurityViolationError(
                                f"Contradictory archive metadata: directory entry '{info.filename}' "
                                f"has unexpected compressed payload ({info.compress_size} bytes)."
                            )
                        is_dir = True
                    else:
                        if file_type == stat.S_IFDIR or (info.external_attr & 0x10) != 0:
                            raise ThemeSecurityViolationError(
                                f"Contradictory archive metadata: non-directory entry '{info.filename}' "
                                f"has directory attribute."
                            )
                        is_dir = False

                    rel_parts = self._normalize_archive_member_path(info.filename)
                    tracker.register(rel_parts, is_dir=is_dir, raw_name=info.filename)

                    if not is_dir:
                        if info.file_size < 0:
                            raise ThemeSecurityViolationError(
                                f"Archive entry '{info.filename}' has invalid negative size."
                            )
                        if info.file_size > self.limits.max_extracted_file_bytes:
                            raise ThemeSecurityViolationError(
                                f"Archive entry '{info.filename}' size ({info.file_size} bytes) exceeds "
                                f"maximum extracted file size ({self.limits.max_extracted_file_bytes} bytes)."
                            )
                        declared_total += info.file_size
                        if declared_total > self.limits.max_total_extracted_bytes:
                            raise ThemeSecurityViolationError(
                                f"Archive total declared size ({declared_total} bytes) exceeds "
                                f"maximum total extracted size ({self.limits.max_total_extracted_bytes} bytes)."
                            )
                        self._check_compression_ratio(
                            uncompressed=info.file_size,
                            compressed=info.compress_size,
                            label=f"archive entry '{info.filename}'",
                        )
                        self._check_compression_ratio(
                            uncompressed=declared_total,
                            compressed=archive_size,
                            label="archive",
                        )
                        file_mode = (unix_mode & 0o777) if (unix_mode & 0o777) else 0o644
                    else:
                        file_mode = 0o755

                    validated_entries.append((info, rel_parts, is_dir, file_mode))

                # Pass 2: stream-extract while enforcing actual decompressed byte and ratio bounds
                actual_total = 0
                for info, rel_parts, is_dir, file_mode in validated_entries:
                    if is_dir:
                        if rel_parts:
                            sub_fd = self._open_safe_extract_subdir_fd(extract_root_fd, rel_parts)
                            os.close(sub_fd)
                    else:
                        with zf.open(info, "r") as src_stream:
                            written = self._extract_regular_file_safe_fd(
                                extract_root_fd,
                                rel_parts,
                                src_stream,
                                file_mode,
                                running_total=actual_total,
                                archive_size=archive_size,
                                member_compressed_size=info.compress_size,
                                member_name=info.filename,
                            )
                            if written != info.file_size:
                                raise ThemeInstallationError(
                                    f"Truncated or inconsistent zip archive entry '{info.filename}': "
                                    f"expected {info.file_size} bytes, got {written}."
                                )
                            actual_total += written
        except ThemeInstallationError:
            raise
        except (
            zipfile.BadZipFile,
            zipfile.LargeZipFile,
            zlib.error,
            RuntimeError,
            NotImplementedError,
            EOFError,
            OSError,
            ValueError,
        ) as exc:
            raise ThemeInstallationError(
                f"Unsupported or corrupted archive format: '{archive_display_name}': {exc}"
            ) from exc

    def _extract_archive_stream_to_fd(
        self,
        archive_file: Any,
        archive_size: int,
        extract_root_fd: int,
        *,
        archive_display_name: str,
        root_mode: int = 0o755,
    ) -> None:
        """Detect format from an already-opened archive file object and extract into pinned extract_root_fd."""
        try:
            archive_file.seek(0)
            is_zip = False
            try:
                is_zip = zipfile.is_zipfile(archive_file)
            except (OSError, ValueError):
                is_zip = False
            archive_file.seek(0)

            if is_zip:
                self._extract_zip_stream_to_fd(
                    archive_file,
                    archive_size,
                    extract_root_fd,
                    archive_display_name=archive_display_name,
                )
            else:
                self._extract_tar_stream_to_fd(
                    archive_file,
                    archive_size,
                    extract_root_fd,
                    archive_display_name=archive_display_name,
                )

            sanitize_permissions_dir_fd(extract_root_fd, root_mode=root_mode)
        except BaseException:
            self._cleanup_extraction_contents_fd(extract_root_fd)
            raise

    def safe_extract_archive(self, archive_path: Path, extraction_root: Path) -> Path:
        """Extract tar or zip archive safely member-by-member using a single archive FD and pinned root dir_fd."""
        archive_path = Path(archive_path)
        archive_fd, archive_size = self._open_archive_input_fd(archive_path)
        with os.fdopen(archive_fd, "rb") as archive_file:
            try:
                extract_root_fd = open_validated_directory_fd(
                    extraction_root, create=True, mode=0o755, label="extraction root"
                )
            except SafeFilesystemError as exc:
                raise ThemeSecurityViolationError(str(exc)) from exc
            except OSError as exc:
                raise ThemeInstallationError(
                    f"Failed to prepare extraction root '{extraction_root}': {exc}"
                ) from exc

            try:
                self._extract_archive_stream_to_fd(
                    archive_file,
                    archive_size,
                    extract_root_fd,
                    archive_display_name=archive_path.name,
                    root_mode=0o755,
                )
                return extraction_root
            finally:
                os.close(extract_root_fd)

    def _sanitize_extracted_permissions(self, root: Path) -> None:
        """Normalize extracted directory and file modes safely via pinned dir_fd + os.fchmod()."""
        root_fd = open_validated_directory_fd(root, create=False, label="extraction root")
        try:
            sanitize_permissions_dir_fd(root_fd)
        finally:
            os.close(root_fd)

    def _has_regular_metadata(self, directory: Path) -> bool:
        for fname in ("metadata.json", "metadata.desktop"):
            st = _lstat_if_exists(directory / fname)
            if st is not None and not stat.S_ISLNK(st.st_mode) and stat.S_ISREG(st.st_mode):
                return True
        return False

    def _has_regular_metadata_fd(self, dir_fd: int) -> bool:
        for fname in ("metadata.json", "metadata.desktop"):
            try:
                st = os.stat(fname, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISLNK(st.st_mode) and stat.S_ISREG(st.st_mode):
                return True
        return False

    def _locate_package_root_fd(self, extract_root_fd: int) -> Tuple[int, Tuple[str, ...]]:
        """Locate the Look and Feel package root inside a pinned extraction dir_fd.

        Returns ``(pkg_dir_fd, rel_parts)`` where the caller owns and must close ``pkg_dir_fd``.
        """
        if self._has_regular_metadata_fd(extract_root_fd):
            return os.dup(extract_root_fd), ()

        level1_names: List[str] = []
        for entry_name in sorted(os.listdir(extract_root_fd)):
            if entry_name.startswith("."):
                continue
            try:
                st = os.stat(entry_name, dir_fd=extract_root_fd, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                continue
            try:
                sub_fd = open_child_dir_fd(
                    extract_root_fd, entry_name, create=False, label="extracted directory"
                )
            except (SafeFilesystemError, OSError):
                continue
            if self._has_regular_metadata_fd(sub_fd):
                return sub_fd, (entry_name,)
            os.close(sub_fd)
            level1_names.append(entry_name)

        for l1_name in level1_names:
            try:
                l1_fd = open_child_dir_fd(
                    extract_root_fd, l1_name, create=False, label="extracted directory"
                )
            except (SafeFilesystemError, OSError):
                continue
            try:
                for l2_name in sorted(os.listdir(l1_fd)):
                    if l2_name.startswith("."):
                        continue
                    try:
                        nst = os.stat(l2_name, dir_fd=l1_fd, follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISLNK(nst.st_mode) or not stat.S_ISDIR(nst.st_mode):
                        continue
                    try:
                        l2_fd = open_child_dir_fd(
                            l1_fd, l2_name, create=False, label="extracted directory"
                        )
                    except (SafeFilesystemError, OSError):
                        continue
                    if self._has_regular_metadata_fd(l2_fd):
                        return l2_fd, (l1_name, l2_name)
                    os.close(l2_fd)
            finally:
                os.close(l1_fd)

        raise ThemeInstallationError(
            "Extracted archive does not contain valid Global Theme metadata (metadata.json or metadata.desktop)."
        )

    def _validate_package_metadata_fd(
        self,
        pkg_dir_fd: int,
        pkg_rel_parts: Tuple[str, ...] = (),
        allow_dirname_fallback: bool = True,
        expected_id: str = "",
    ) -> _ValidatedPackageMetadata:
        """Single source of truth for FD-pinned Look and Feel package metadata validation.

        Validates metadata file presence/type (rejecting symlinks and non-regular files),
        enforces MAX_METADATA_FILE_BYTES, validates JSON/desktop syntax, KPackageStructure,
        package ID allowlist, and optional expected_id consistency.
        """
        if expected_id and not is_valid_package_id(expected_id):
            raise ThemeSecurityViolationError(f"Unacceptable theme package ID: '{expected_id}'")

        id_field_present = False
        raw_meta_id: Optional[str] = None
        theme_name = ""
        version = "1.0"
        author = "KDE Community"
        description = "Global Theme package"

        def _stat_child(name: str) -> Optional[os.stat_result]:
            try:
                return os.stat(name, dir_fd=pkg_dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                return None

        meta_json_st = _stat_child("metadata.json")
        meta_desk_st = _stat_child("metadata.desktop")

        if meta_json_st is not None:
            if stat.S_ISLNK(meta_json_st.st_mode) or not stat.S_ISREG(meta_json_st.st_mode):
                raise ThemeSecurityViolationError(
                    "Package metadata.json is a symbolic link or not a regular file."
                )
            try:
                raw_bytes = read_regular_file_dir_fd(
                    pkg_dir_fd, "metadata.json", max_bytes=MAX_METADATA_FILE_BYTES
                )
                data = json.loads(raw_bytes.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ThemeInstallationError("Malformed metadata.json: root must be a JSON object.")
                structure = data.get("KPackageStructure", "")
                kplugin = data.get("KPlugin", {})
                if not isinstance(kplugin, dict):
                    raise ThemeInstallationError("Malformed metadata.json: KPlugin must be an object.")
                if "Id" in kplugin:
                    id_field_present = True
                    if not isinstance(kplugin["Id"], str):
                        raise ThemeSecurityViolationError("Invalid package identifier type in metadata.json.")
                    raw_meta_id = kplugin["Id"]
                raw_name = kplugin.get("Name", "")
                if isinstance(raw_name, str) and raw_name.strip():
                    theme_name = raw_name.strip()
                if "Version" in kplugin and kplugin["Version"] is not None:
                    version = str(kplugin["Version"])
                raw_desc = kplugin.get("Description", "")
                if isinstance(raw_desc, str) and raw_desc:
                    description = raw_desc
                authors = kplugin.get("Authors", [])
                if authors and isinstance(authors, list):
                    first = authors[0]
                    if isinstance(first, dict) and isinstance(first.get("Name"), str) and first.get("Name"):
                        author = first["Name"]
                    elif isinstance(first, str) and first:
                        author = first

                if structure and structure != "Plasma/LookAndFeel":
                    contents_st = _stat_child("contents")
                    if contents_st is None or stat.S_ISLNK(contents_st.st_mode) or not stat.S_ISDIR(contents_st.st_mode):
                        raise ThemeInstallationError(
                            f"Incompatible package structure: '{structure}', expected 'Plasma/LookAndFeel'."
                        )
            except ThemeInstallationError:
                raise
            except SafeFilesystemError as e:
                raise ThemeSecurityViolationError(str(e)) from e
            except (json.JSONDecodeError, UnicodeDecodeError) as e:
                raise ThemeInstallationError(f"Malformed metadata.json in package: {e}") from e
        elif meta_desk_st is not None:
            if stat.S_ISLNK(meta_desk_st.st_mode) or not stat.S_ISREG(meta_desk_st.st_mode):
                raise ThemeSecurityViolationError(
                    "Package metadata.desktop is a symbolic link or not a regular file."
                )
            try:
                raw_bytes = read_regular_file_dir_fd(
                    pkg_dir_fd, "metadata.desktop", max_bytes=MAX_METADATA_FILE_BYTES
                )
                cfg = configparser.ConfigParser(interpolation=None)
                cfg.optionxform = str
                cfg.read_string(raw_bytes.decode("utf-8"))
                if not cfg.sections():
                    raise ThemeInstallationError("Malformed metadata.desktop in package: no sections found.")
                sec = "Desktop Entry" if cfg.has_section("Desktop Entry") else cfg.sections()[0]
                if cfg.has_option(sec, "X-KDE-PluginInfo-Name"):
                    id_field_present = True
                    raw_meta_id = cfg.get(sec, "X-KDE-PluginInfo-Name", fallback="")
                raw_name = cfg.get(sec, "Name", fallback="").strip()
                if raw_name:
                    theme_name = raw_name
                description = cfg.get(sec, "Comment", fallback=description)
                author = cfg.get(sec, "X-KDE-PluginInfo-Author", fallback=author)
                version = cfg.get(sec, "X-KDE-PluginInfo-Version", fallback=version)
            except ThemeInstallationError:
                raise
            except SafeFilesystemError as e:
                raise ThemeSecurityViolationError(str(e)) from e
            except Exception as e:
                raise ThemeInstallationError(f"Malformed metadata.desktop in package: {e}") from e
        else:
            raise ThemeInstallationError("Package is missing metadata.json or metadata.desktop.")

        if id_field_present:
            if not raw_meta_id or raw_meta_id.strip() != raw_meta_id or not is_valid_package_id(raw_meta_id):
                raise ThemeSecurityViolationError(
                    f"Invalid or empty package identifier '{raw_meta_id}' in package metadata."
                )
            package_id = raw_meta_id
        else:
            if not allow_dirname_fallback:
                raise ThemeSecurityViolationError("Package metadata is missing a required package identifier.")
            if not pkg_rel_parts:
                raise ThemeSecurityViolationError(
                    "Package metadata omitted Id at archive root; refusing to derive ID from staging directory."
                )
            fallback_name = pkg_rel_parts[-1]
            if not is_valid_package_id(fallback_name):
                raise ThemeSecurityViolationError(
                    f"Invalid package identifier derived from directory '{fallback_name}'."
                )
            package_id = fallback_name

        if expected_id and package_id != expected_id:
            raise ThemeSecurityViolationError(
                f"archive package ID '{package_id}' does not match expected ID '{expected_id}'."
            )

        return _ValidatedPackageMetadata(
            package_id=package_id,
            name=theme_name or package_id,
            version=version,
            author=author,
            description=description,
        )

    def locate_package_root(self, extraction_root: Path) -> Path:
        """Find the root directory of the Look and Feel package within extracted files."""
        # Check root itself
        if self._has_regular_metadata(extraction_root):
            return extraction_root

        # Check immediate non-symlink, non-hidden subdirectories
        subdirs: List[Path] = []
        for p in sorted(extraction_root.iterdir()):
            st = _lstat_if_exists(p)
            if st is not None and not stat.S_ISLNK(st.st_mode) and stat.S_ISDIR(st.st_mode) and not p.name.startswith("."):
                subdirs.append(p)
                if self._has_regular_metadata(p):
                    return p

        # Recursive search for metadata up to 2 levels deep (skipping symlinks and dot-prefixed dirs)
        for s in subdirs:
            for nested in sorted(s.iterdir()):
                nst = _lstat_if_exists(nested)
                if (
                    nst is not None
                    and not stat.S_ISLNK(nst.st_mode)
                    and stat.S_ISDIR(nst.st_mode)
                    and not nested.name.startswith(".")
                    and self._has_regular_metadata(nested)
                ):
                    return nested

        raise ThemeInstallationError(
            "Extracted archive does not contain valid Global Theme metadata (metadata.json or metadata.desktop)."
        )

    def validate_package_metadata(
        self,
        pkg_dir: Path,
        extraction_root: Optional[Path] = None,
        allow_dirname_fallback: bool = True,
    ) -> Tuple[str, str]:
        """Validate package structure and return (package_id, theme_name)."""
        meta_json = pkg_dir / "metadata.json"
        meta_desktop = pkg_dir / "metadata.desktop"

        id_field_present = False
        raw_meta_id: Optional[str] = None
        theme_name = ""

        meta_json_st = _lstat_if_exists(meta_json)
        meta_desk_st = _lstat_if_exists(meta_desktop)

        if meta_json_st is not None and not stat.S_ISLNK(meta_json_st.st_mode) and stat.S_ISREG(meta_json_st.st_mode):
            try:
                with open(meta_json, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if not isinstance(data, dict):
                        raise ThemeInstallationError("Malformed metadata.json: root must be a JSON object.")
                    structure = data.get("KPackageStructure", "")
                    kplugin = data.get("KPlugin", {})
                    if not isinstance(kplugin, dict):
                        raise ThemeInstallationError("Malformed metadata.json: KPlugin must be an object.")
                    if "Id" in kplugin:
                        id_field_present = True
                        if not isinstance(kplugin["Id"], str):
                            raise ThemeSecurityViolationError("Invalid package identifier type in metadata.json.")
                        raw_meta_id = kplugin["Id"]
                    theme_name = kplugin.get("Name", "") if isinstance(kplugin.get("Name", ""), str) else ""

                    # If KPackageStructure is specified, verify compatibility
                    if structure and structure != "Plasma/LookAndFeel":
                        # Some themes omit structure or set to Plasma/Generic, allow if contents exists
                        if not (pkg_dir / "contents").is_dir():
                            raise ThemeInstallationError(
                                f"Incompatible package structure: '{structure}', expected 'Plasma/LookAndFeel'."
                            )
            except json.JSONDecodeError as e:
                raise ThemeInstallationError(f"Malformed metadata.json in package: {e}")
        elif meta_desk_st is not None and not stat.S_ISLNK(meta_desk_st.st_mode) and stat.S_ISREG(meta_desk_st.st_mode):
            try:
                cfg = configparser.ConfigParser(interpolation=None)
                cfg.optionxform = str
                cfg.read(meta_desktop, encoding="utf-8")
                sec = "Desktop Entry" if cfg.has_section("Desktop Entry") else cfg.sections()[0]
                if cfg.has_option(sec, "X-KDE-PluginInfo-Name"):
                    id_field_present = True
                    raw_meta_id = cfg.get(sec, "X-KDE-PluginInfo-Name", fallback="")
                theme_name = cfg.get(sec, "Name", fallback="")
            except Exception as e:
                raise ThemeInstallationError(f"Malformed metadata.desktop in package: {e}")
        else:
            raise ThemeInstallationError("Package is missing metadata.json or metadata.desktop.")

        # If metadata explicitly declared an Id field (even if empty), validate strictly with NO fallback
        if id_field_present:
            if not raw_meta_id or raw_meta_id.strip() != raw_meta_id or not is_valid_package_id(raw_meta_id):
                raise ThemeSecurityViolationError(
                    f"Invalid or empty package identifier '{raw_meta_id}' in package metadata."
                )
            package_id = raw_meta_id
        else:
            # Fallback only when metadata genuinely omitted the Id field, API permits it,
            # and pkg_dir is NOT the temporary extraction root itself.
            if not allow_dirname_fallback:
                raise ThemeSecurityViolationError("Package metadata is missing a required package identifier.")
            if extraction_root is not None and pkg_dir.resolve() == extraction_root.resolve():
                raise ThemeSecurityViolationError(
                    "Package metadata omitted Id at archive root; refusing to derive ID from staging directory."
                )
            fallback_name = pkg_dir.name
            if not is_valid_package_id(fallback_name):
                raise ThemeSecurityViolationError(
                    f"Invalid package identifier derived from directory '{fallback_name}'."
                )
            package_id = fallback_name

        return package_id, (theme_name.strip() if theme_name else "") or package_id

    def _verify_installed_package_fd(
        self,
        pkg_dir_fd: int,
        expected_id: str,
        display_path: Path,
        is_user: bool = True,
    ) -> Optional[InstalledThemeInfo]:
        """Build and verify InstalledThemeInfo exclusively from a pinned package directory descriptor.

        Delegates all metadata validity checks to the shared _validate_package_metadata_fd()
        validator and reads optional contents/defaults strictly via dir_fd without re-resolving
        filesystem paths or using /proc/self/fd.
        """
        if not expected_id or not is_valid_package_id(expected_id):
            return None

        try:
            validated = self._validate_package_metadata_fd(
                pkg_dir_fd,
                pkg_rel_parts=(expected_id,),
                allow_dirname_fallback=True,
                expected_id=expected_id,
            )
        except (ThemeInstallationError, ThemeSecurityViolationError):
            return None

        def _stat_child(name: str) -> Optional[os.stat_result]:
            try:
                return os.stat(name, dir_fd=pkg_dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                return None

        # Parse contents/defaults strictly via pinned descriptors
        components: Dict[str, str] = {}
        has_defaults = False
        contents_st = _stat_child("contents")
        if contents_st is not None and not stat.S_ISLNK(contents_st.st_mode) and stat.S_ISDIR(contents_st.st_mode):
            contents_fd = -1
            try:
                contents_fd = open_child_dir_fd(
                    pkg_dir_fd, "contents", create=False, label="package contents directory"
                )
                try:
                    def_st = os.stat("defaults", dir_fd=contents_fd, follow_symlinks=False)
                except FileNotFoundError:
                    def_st = None
                if (
                    def_st is not None
                    and not stat.S_ISLNK(def_st.st_mode)
                    and stat.S_ISREG(def_st.st_mode)
                    and def_st.st_size <= MAX_METADATA_FILE_BYTES
                ):
                    try:
                        def_bytes = read_regular_file_dir_fd(
                            contents_fd, "defaults", max_bytes=MAX_METADATA_FILE_BYTES
                        )
                        has_defaults = True
                        cfg = configparser.ConfigParser(interpolation=None)
                        cfg.optionxform = str
                        cfg.read_string(def_bytes.decode("utf-8"))
                        for sec in cfg.sections():
                            for k, v in cfg.items(sec):
                                components[f"[{sec}] {k}"] = v
                                if "kdeglobals" in sec and k == "ColorScheme":
                                    components["Color Scheme"] = v
                                elif "kdeglobals" in sec and k == "widgetStyle":
                                    components["Widget Style"] = v
                                elif "kdeglobals" in sec and k == "Theme" and "Icons" in sec:
                                    components["Icon Theme"] = v
                                elif "plasmarc" in sec and k == "name" and "Theme" in sec:
                                    components["Plasma Desktop Theme"] = v
                                elif "kcminputrc" in sec and k == "cursorTheme":
                                    components["Cursor Theme"] = v
                                elif "Wallpaper" in sec and k == "Image":
                                    components["Wallpaper"] = v
                                elif "kwinrc" in sec and "kdecoration2" in sec and k == "theme":
                                    components["Window Decoration"] = v
                                elif "kwinrc" in sec and "WindowSwitcher" in sec:
                                    components["Window Switcher"] = v
                    except (SafeFilesystemError, OSError, configparser.Error, UnicodeDecodeError):
                        pass
            except (SafeFilesystemError, OSError):
                pass
            finally:
                if contents_fd >= 0:
                    os.close(contents_fd)

        return InstalledThemeInfo(
            id=validated.package_id,
            name=validated.name,
            path=str(display_path),
            version=validated.version,
            author=validated.author,
            description=validated.description,
            is_user_installed=is_user,
            components=components,
            has_defaults=has_defaults,
        )

    def _install_from_archive_fd(
        self,
        archive_file: Any,
        archive_size: int,
        archive_display_name: str,
        root_fd: int,
        expected_id: str = "",
        force_overwrite: bool = True,
    ) -> Tuple[bool, str, Optional[InstalledThemeInfo]]:
        """Extract, validate, stage, promote, and roll back exclusively inside a pinned root_fd."""
        root_st = os.fstat(root_fd)
        extract_staging_name = f".extract_{secrets.token_hex(12)}"
        extract_staging_fd = -1
        pkg_dir_fd = -1
        staging_fd = -1
        extract_staging_created = False

        def _stat_in_root(name: str) -> Optional[os.stat_result]:
            try:
                return os.stat(name, dir_fd=root_fd, follow_symlinks=False)
            except FileNotFoundError:
                return None

        try:
            # Create private 0o700 extraction staging directory inside pinned root_fd (no TMPDIR)
            try:
                os.mkdir(extract_staging_name, 0o700, dir_fd=root_fd)
                extract_staging_created = True
                extract_staging_fd = open_child_dir_fd(
                    root_fd, extract_staging_name, create=False, label="extraction staging directory"
                )
                os.fchmod(extract_staging_fd, 0o700)
                if os.fstat(extract_staging_fd).st_dev != root_st.st_dev:
                    raise ThemeSecurityViolationError(
                        "Security violation: extraction staging directory is on a different filesystem."
                    )
            except SafeFilesystemError as e:
                return False, f"Security check failed: {e}", None
            except ThemeSecurityViolationError as e:
                return False, f"Security check failed: {e}", None
            except OSError as e:
                return False, f"Failed to create extraction staging directory: {e}", None

            # Extract directly from already-opened archive stream into pinned extract_staging_fd
            try:
                self._extract_archive_stream_to_fd(
                    archive_file,
                    archive_size,
                    extract_staging_fd,
                    archive_display_name=archive_display_name,
                    root_mode=0o700,
                )
            except ThemeSecurityViolationError as e:
                return False, f"Security check failed: {e}", None
            except Exception as e:
                return False, f"Failed to extract theme package: {e}", None

            # Discover and validate package metadata via pinned descriptors
            try:
                pkg_dir_fd, pkg_rel_parts = self._locate_package_root_fd(extract_staging_fd)
                validated_meta = self._validate_package_metadata_fd(
                    pkg_dir_fd, pkg_rel_parts, expected_id=expected_id
                )
                pkg_id = validated_meta.package_id
            except ThemeSecurityViolationError as e:
                return False, f"Security check failed: {e}", None
            except ThemeInstallationError as e:
                return False, f"Package validation error: {e}", None

            target_id = pkg_id
            if not is_valid_package_id(target_id):
                return False, f"Invalid theme package identifier: '{target_id}'", None

            target_dir = self.user_install_dir / target_id
            nonce = secrets.token_hex(12)
            staging_name = f".staging_{target_id}_{nonce}"
            backup_name = f".backup_{target_id}_{nonce}"
            had_existing = False
            swapped = False

            existing_st = _stat_in_root(target_id)
            if existing_st is not None:
                if stat.S_ISLNK(existing_st.st_mode):
                    return (
                        False,
                        f"Security violation: theme path '{target_dir}' is a symbolic link.",
                        None,
                    )
                if not stat.S_ISDIR(existing_st.st_mode):
                    return (
                        False,
                        f"Security violation: theme path '{target_dir}' is not a directory.",
                        None,
                    )
                if not force_overwrite:
                    return False, f"Theme '{target_id}' is already installed.", None

            try:
                # Exclusive 0o700 staging directory inside the same pinned root_fd (same filesystem)
                os.mkdir(staging_name, 0o700, dir_fd=root_fd)
                staging_fd = open_child_dir_fd(
                    root_fd, staging_name, create=False, label="staging directory"
                )
                os.fchmod(staging_fd, 0o700)
                staging_st = os.fstat(staging_fd)
                if staging_st.st_dev != root_st.st_dev:
                    raise ThemeSecurityViolationError(
                        "Security violation: staging directory is on a different filesystem."
                    )

                copy_tree_dir_fd(pkg_dir_fd, staging_fd)

                # Release and remove extraction staging immediately once copied into promotion staging
                os.close(pkg_dir_fd)
                pkg_dir_fd = -1
                os.close(extract_staging_fd)
                extract_staging_fd = -1
                _rmtree_dir_fd(root_fd, extract_staging_name)
                extract_staging_created = False

                # Pre-swap verification strictly via pinned staging_fd (no path re-resolution)
                st_staged = _stat_in_root(staging_name)
                if (
                    st_staged is None
                    or stat.S_ISLNK(st_staged.st_mode)
                    or not stat.S_ISDIR(st_staged.st_mode)
                    or st_staged.st_dev != staging_st.st_dev
                    or st_staged.st_ino != staging_st.st_ino
                ):
                    raise ThemeSecurityViolationError(
                        f"Staging path '{staging_name}' is missing or invalid."
                    )
                staged_meta = self._verify_installed_package_fd(
                    staging_fd, target_id, target_dir, is_user=True
                )
                if not staged_meta:
                    raise ThemeInstallationError("Staged package failed pre-swap verification.")

                # Normalize promoted directory permissions to 0o755 via pinned staging_fd before rename
                os.fchmod(staging_fd, 0o755)
                os.close(staging_fd)
                staging_fd = -1

                # Re-stat target via the SAME pinned root_fd immediately before swap
                pre_target_st = _stat_in_root(target_id)
                if pre_target_st is not None:
                    if stat.S_ISLNK(pre_target_st.st_mode):
                        raise ThemeSecurityViolationError(
                            f"Security violation: theme path '{target_dir}' is a symbolic link."
                        )
                    if not stat.S_ISDIR(pre_target_st.st_mode):
                        raise ThemeSecurityViolationError(
                            f"Security violation: theme path '{target_dir}' is not a directory."
                        )
                    if _stat_in_root(backup_name) is not None:
                        raise ThemeSecurityViolationError(
                            f"Backup path '{backup_name}' already exists unexpectedly."
                        )
                    os.rename(target_id, backup_name, src_dir_fd=root_fd, dst_dir_fd=root_fd)
                    had_existing = True

                # Atomic dir_fd-relative swap into final target (guaranteed same filesystem)
                st_staging_pre = _stat_in_root(staging_name)
                if (
                    st_staging_pre is None
                    or stat.S_ISLNK(st_staging_pre.st_mode)
                    or not stat.S_ISDIR(st_staging_pre.st_mode)
                ):
                    raise ThemeSecurityViolationError(
                        f"Staging path '{staging_name}' is missing or invalid."
                    )
                os.rename(staging_name, target_id, src_dir_fd=root_fd, dst_dir_fd=root_fd)
                swapped = True

                # Post-install verification strictly via pinned root_fd -> final_fd (immune to ancestor swaps)
                final_fd = -1
                try:
                    final_fd = open_child_dir_fd(
                        root_fd, target_id, create=False, label="installed theme directory"
                    )
                    final_st = os.fstat(final_fd)
                    if final_st.st_dev != staging_st.st_dev or final_st.st_ino != staging_st.st_ino:
                        raise ThemeSecurityViolationError(
                            f"Installed package inode mismatch at '{target_dir}'."
                        )
                    meta = self._verify_installed_package_fd(
                        final_fd, target_id, target_dir, is_user=True
                    )
                except SafeFilesystemError as e:
                    raise ThemeSecurityViolationError(str(e)) from e
                finally:
                    if final_fd >= 0:
                        os.close(final_fd)

                if not meta:
                    raise ThemeInstallationError(
                        f"Installed package verification failed at '{target_dir}'."
                    )

                # Clean up backup on verified success via the SAME pinned root_fd
                if had_existing:
                    try:
                        _rmtree_dir_fd(root_fd, backup_name)
                    except (OSError, ThemeSecurityViolationError):
                        pass

                return True, f"Successfully installed Global Theme '{meta.name}' ({meta.id}).", meta

            except Exception as e:
                if staging_fd >= 0:
                    os.close(staging_fd)
                    staging_fd = -1

                # Roll back ALL partial state exclusively via the SAME pinned root_fd
                rollback_errors: List[str] = []
                st_staging = _stat_in_root(staging_name)
                if st_staging is not None and not stat.S_ISLNK(st_staging.st_mode) and stat.S_ISDIR(st_staging.st_mode):
                    try:
                        _rmtree_dir_fd(root_fd, staging_name)
                    except Exception as rb_e:
                        rollback_errors.append(f"failed to remove staging directory: {rb_e}")

                # Never delete the original target unless this operation actually swapped into it
                if swapped:
                    st_target = _stat_in_root(target_id)
                    if st_target is not None and not stat.S_ISLNK(st_target.st_mode) and stat.S_ISDIR(st_target.st_mode):
                        try:
                            _rmtree_dir_fd(root_fd, target_id)
                        except Exception as rb_e:
                            rollback_errors.append(f"failed to remove partial installation: {rb_e}")

                rolled_back_note = ""
                if had_existing:
                    st_backup = _stat_in_root(backup_name)
                    if st_backup is not None and not stat.S_ISLNK(st_backup.st_mode) and stat.S_ISDIR(st_backup.st_mode):
                        st_target_after = _stat_in_root(target_id)
                        if st_target_after is None:
                            try:
                                os.rename(backup_name, target_id, src_dir_fd=root_fd, dst_dir_fd=root_fd)
                                rolled_back_note = " Previous theme installation was automatically restored."
                            except Exception as rb_e:
                                rollback_errors.append(f"failed to restore previous theme: {rb_e}")
                        else:
                            rollback_errors.append(
                                "target directory still exists; cannot restore previous theme safely"
                            )
                    else:
                        rollback_errors.append(
                            "backup directory missing or is a symbolic link; cannot restore previous theme"
                        )

                if rollback_errors:
                    rolled_back_note = f" ROLLBACK FAILED: {'; '.join(rollback_errors)}."
                return False, f"Installation failed: {e}.{rolled_back_note}", None
        finally:
            if staging_fd >= 0:
                os.close(staging_fd)
            if pkg_dir_fd >= 0:
                os.close(pkg_dir_fd)
            if extract_staging_fd >= 0:
                os.close(extract_staging_fd)
            if extract_staging_created:
                st_ext = _stat_in_root(extract_staging_name)
                if st_ext is not None and not stat.S_ISLNK(st_ext.st_mode) and stat.S_ISDIR(st_ext.st_mode):
                    try:
                        _rmtree_dir_fd(root_fd, extract_staging_name)
                    except (OSError, ThemeSecurityViolationError):
                        pass

    def install_from_archive(
        self,
        archive_path: Path,
        expected_id: str = "",
        force_overwrite: bool = True,
    ) -> Tuple[bool, str, Optional[InstalledThemeInfo]]:
        """Validate archive and atomically install Look and Feel package using a single pinned root_fd."""
        if self._is_safe_mode_blocked():
            return False, "Safe Mode active: installing themes into user KDE directory is blocked.", None

        ok_root, resolved_root, root_err = self._validate_install_root(must_exist=False)
        if not ok_root or resolved_root is None:
            return False, root_err, None

        if expected_id and not is_valid_package_id(expected_id):
            return False, f"Unacceptable theme package ID: '{expected_id}'", None

        archive_path = Path(archive_path)
        try:
            archive_fd, archive_size = self._open_archive_input_fd(archive_path)
        except ThemeSecurityViolationError as e:
            return False, f"Security check failed: {e}", None
        except ThemeInstallationError as e:
            return False, f"Failed to extract theme package: {e}", None

        with os.fdopen(archive_fd, "rb") as archive_file:
            try:
                root_fd = open_validated_directory_fd(
                    self.user_install_dir, create=True, mode=0o755, label="install directory"
                )
            except SafeFilesystemError as e:
                return False, str(e), None
            except OSError as e:
                return False, f"Failed to prepare install directory '{self.user_install_dir}': {e}", None

            try:
                return self._install_from_archive_fd(
                    archive_file,
                    archive_size,
                    archive_path.name,
                    root_fd,
                    expected_id=expected_id,
                    force_overwrite=force_overwrite,
                )
            finally:
                os.close(root_fd)

    def download_and_install(
        self,
        download_url: str,
        expected_md5: str = "",
        theme_id: str = "",
        progress_callback: Optional[Callable[[int, int, float, str], None]] = None,
    ) -> Tuple[bool, str, Optional[InstalledThemeInfo]]:
        """Full safe workflow: download into pinned in-root 0o700 staging, verify hash, validate, and install."""
        if self._is_safe_mode_blocked():
            return False, "Safe Mode active: downloading and installing themes is blocked.", None
        try:
            validate_https_url(download_url)
        except ThemeSecurityViolationError as e:
            return False, f"Security check failed: {e}", None
        if theme_id and not is_valid_package_id(theme_id):
            return False, f"Security check failed: invalid target theme identifier '{theme_id}'.", None
        ok_root, _, root_err = self._validate_install_root(must_exist=False)
        if not ok_root:
            return False, root_err, None

        try:
            root_fd = open_validated_directory_fd(
                self.user_install_dir, create=True, mode=0o755, label="install directory"
            )
        except SafeFilesystemError as e:
            return False, str(e), None
        except OSError as e:
            return False, f"Failed to prepare install directory '{self.user_install_dir}': {e}", None

        dl_staging_name = f".download_{secrets.token_hex(12)}"
        dl_staging_fd = -1
        dl_staging_created = False
        try:
            root_st = os.fstat(root_fd)
            try:
                os.mkdir(dl_staging_name, 0o700, dir_fd=root_fd)
                dl_staging_created = True
                dl_staging_fd = open_child_dir_fd(
                    root_fd, dl_staging_name, create=False, label="download staging directory"
                )
                os.fchmod(dl_staging_fd, 0o700)
                if os.fstat(dl_staging_fd).st_dev != root_st.st_dev:
                    return (
                        False,
                        "Security violation: download staging directory is on a different filesystem.",
                        None,
                    )
            except SafeFilesystemError as e:
                return False, str(e), None
            except OSError as e:
                return False, f"Failed to create download staging directory: {e}", None

            archive_filename = "package_download.archive"
            try:
                if progress_callback:
                    progress_callback(0, 0, 0.0, "Starting download...")
                self.downloader.download_to_dir_fd(
                    url=download_url,
                    parent_fd=dl_staging_fd,
                    filename=archive_filename,
                    expected_md5=expected_md5,
                    progress_callback=progress_callback,
                    max_bytes=self.limits.max_download_bytes,
                )
            except ThemeInstallationError as e:
                return False, f"Download failed: {e}", None
            except Exception as e:
                return False, f"Unexpected download failure: {e}", None

            if progress_callback:
                progress_callback(100, 100, 100.0, "Validating and extracting package...")

            try:
                archive_fd, archive_size = self._open_archive_input_fd(
                    Path(archive_filename),
                    dir_fd=dl_staging_fd,
                    display_name=archive_filename,
                )
            except ThemeSecurityViolationError as e:
                return False, f"Security check failed: {e}", None
            except ThemeInstallationError as e:
                return False, f"Failed to extract theme package: {e}", None

            with os.fdopen(archive_fd, "rb") as archive_file:
                return self._install_from_archive_fd(
                    archive_file,
                    archive_size,
                    archive_filename,
                    root_fd,
                    expected_id=theme_id,
                    force_overwrite=True,
                )
        finally:
            if dl_staging_fd >= 0:
                os.close(dl_staging_fd)
            if dl_staging_created:
                try:
                    st_dl = os.stat(dl_staging_name, dir_fd=root_fd, follow_symlinks=False)
                    if not stat.S_ISLNK(st_dl.st_mode) and stat.S_ISDIR(st_dl.st_mode):
                        _rmtree_dir_fd(root_fd, dl_staging_name)
                except (OSError, ThemeSecurityViolationError):
                    pass
            os.close(root_fd)

    def uninstall_theme(self, theme_id: str) -> Tuple[bool, str]:
        """Safely remove a user-installed Look and Feel theme package using a single pinned root_fd."""
        if self._is_safe_mode_blocked():
            return False, "Safe Mode active: uninstalling themes from user KDE directory is blocked."

        if not is_valid_package_id(theme_id):
            return False, f"Invalid theme package identifier: '{theme_id}'"

        try:
            root_fd = open_validated_directory_fd(
                self.user_install_dir, create=False, label="install directory"
            )
        except FileNotFoundError:
            return False, f"Install directory '{self.user_install_dir}' does not exist."
        except SafeFilesystemError as e:
            return False, str(e)
        except OSError as e:
            return False, f"Failed to open install directory '{self.user_install_dir}': {e}"

        try:
            target_dir = self.user_install_dir / theme_id
            try:
                target_st = os.stat(theme_id, dir_fd=root_fd, follow_symlinks=False)
            except FileNotFoundError:
                return False, f"Theme '{theme_id}' is not installed in user look-and-feel directory."

            if stat.S_ISLNK(target_st.st_mode):
                return False, f"Security violation: theme path '{target_dir}' is a symbolic link."
            if not stat.S_ISDIR(target_st.st_mode):
                return False, f"Security violation: theme path '{target_dir}' is not a directory."

            _rmtree_dir_fd(root_fd, theme_id)
            return True, f"Successfully uninstalled theme '{theme_id}'."
        except ThemeSecurityViolationError as e:
            return False, str(e)
        except Exception as e:
            return False, f"Failed to uninstall theme '{theme_id}': {e}"
        finally:
            os.close(root_fd)
