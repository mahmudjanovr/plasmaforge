"""Pytest shared fixtures and pre-import environment isolation."""

import atexit
import os
import shutil
import tempfile
from pathlib import Path

# Isolate HOME and all XDG directories BEFORE importing PySide6 or any
# plasmaforge module so module-level defaults (e.g. ALLOWED_CONFIG_FILES,
# BackupManager, QStandardPaths) can never read or mutate the real user's
# KDE configuration, PlasmaForge config, snapshots, or caches.
_TEMP_ROOT = Path(tempfile.gettempdir()).resolve()
_ISOLATED_ROOT = Path(tempfile.mkdtemp(prefix="plasmaforge-pytest-")).resolve()
_ISOLATED_HOME = _ISOLATED_ROOT / "home"
_ISOLATED_CONFIG = _ISOLATED_HOME / ".config"
_ISOLATED_DATA = _ISOLATED_HOME / ".local" / "share"
_ISOLATED_CACHE = _ISOLATED_HOME / ".cache"

for _directory in (_ISOLATED_CONFIG, _ISOLATED_DATA, _ISOLATED_CACHE):
    _directory.mkdir(parents=True, exist_ok=True)

_ORIGINAL_HOME = os.environ.get("HOME")
os.environ["HOME"] = str(_ISOLATED_HOME)
os.environ["XDG_CONFIG_HOME"] = str(_ISOLATED_CONFIG)
os.environ["XDG_DATA_HOME"] = str(_ISOLATED_DATA)
os.environ["XDG_CACHE_HOME"] = str(_ISOLATED_CACHE)


def _cleanup_isolated_env() -> None:
    """Safely remove the temporary pytest environment directory."""
    try:
        resolved = _ISOLATED_ROOT.resolve()
        if resolved.exists() and resolved.is_relative_to(_TEMP_ROOT) and resolved != _TEMP_ROOT:
            shutil.rmtree(resolved, ignore_errors=True)
    except Exception:
        pass


atexit.register(_cleanup_isolated_env)

import pytest  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402


def pytest_unconfigure(config: pytest.Config) -> None:
    """Clean up isolated temporary test directories after pytest finishes."""
    _cleanup_isolated_env()


@pytest.fixture(autouse=True)
def _isolate_per_test_xdg_and_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Isolate HOME and XDG_* per test under tmp_path without touching TMPDIR or live test flags."""
    test_home = tmp_path / "pf_home"
    test_config = test_home / ".config"
    test_data = test_home / ".local" / "share"
    test_cache = test_home / ".cache"

    for directory in (test_config, test_data, test_cache):
        directory.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("HOME", str(test_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(test_config))
    monkeypatch.setenv("XDG_DATA_HOME", str(test_data))
    monkeypatch.setenv("XDG_CACHE_HOME", str(test_cache))


@pytest.fixture(autouse=True)
def _reset_global_config_cache() -> None:
    """Prevent cached AppConfig singleton from leaking state across tests."""
    import plasmaforge.core.config as cfg_mod

    cfg_mod._GLOBAL_CONFIG = None
    yield
    cfg_mod._GLOBAL_CONFIG = None


@pytest.fixture(scope="session")
def qapp() -> QGuiApplication:
    """Session-wide offscreen QGuiApplication fixture."""
    app = QGuiApplication.instance()
    if app is None:
        app = QGuiApplication(["test", "-platform", "offscreen"])
    return app

