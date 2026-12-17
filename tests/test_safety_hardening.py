"""Phase 10.1 regression tests for test isolation, live gating, CLI safe mode,
headless diagnostics, and the Restore Safety Policy.
"""

from __future__ import annotations

import builtins
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from plasmaforge.core import config as config_mod
from plasmaforge.core.adapter_boundary import ALLOWED_CONFIG_FILES
from plasmaforge.core.backup_manager import BackupManager
from plasmaforge.core.color_scheme_applier import KdeColorSchemeApplier
from plasmaforge.core.global_theme_applier import GlobalThemeApplier
from plasmaforge.core.system_info import (
    SystemInfo,
    format_diagnostics_report,
    get_system_info,
)
from plasmaforge.core.transaction import ApplyOperation, TransactionalSafetyEngine

REPO_ROOT = Path(__file__).resolve().parent.parent


# ==============================================================================
# Task 2 — Test Isolation
# ==============================================================================


def test_xdg_and_home_are_isolated_in_tempdir() -> None:
    """Verify conftest.py isolates HOME and XDG_* inside the system temp dir."""
    temp_root = Path(tempfile.gettempdir()).resolve()

    for env_var in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        val = os.environ.get(env_var)
        assert val, f"{env_var} must be set during pytest"
        resolved = Path(val).resolve()
        assert resolved.is_relative_to(temp_root), (
            f"{env_var}={resolved} is not isolated under {temp_root}"
        )

    assert config_mod.get_default_config_dir().resolve().is_relative_to(temp_root)
    assert config_mod.get_default_backup_dir().resolve().is_relative_to(temp_root)

    for fname, path in ALLOWED_CONFIG_FILES.items():
        assert path.resolve().is_relative_to(temp_root), (
            f"ALLOWED_CONFIG_FILES[{fname!r}]={path} escaped temp isolation"
        )


# ==============================================================================
# Task 3 — Live Test Gating
# ==============================================================================


def test_disposable_panel_test_is_gated_even_when_dbus_is_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even if a live Plasma 6 D-Bus session is active, disposable panel test skips
    unless PLASMAFORGE_LIVE_KDE_TESTS=1 is explicitly set.
    """
    from tests.test_e2e_desktop_validation import (
        test_live_kde_disposable_panel_widget_lifecycle,
    )

    monkeypatch.delenv("PLASMAFORGE_LIVE_KDE_TESTS", raising=False)
    mock_editor = MagicMock()
    mock_editor.is_live_dbus_supported.return_value = True

    with patch(
        "tests.test_e2e_desktop_validation.KdePanelLiveEditor",
        return_value=mock_editor,
    ):
        with pytest.raises(pytest.skip.Exception) as exc_info:
            test_live_kde_disposable_panel_widget_lifecycle()

    assert "PLASMAFORGE_LIVE_KDE_TESTS=1" in str(exc_info.value)
    mock_editor.execute_script.assert_not_called()


# ==============================================================================
# Task 4 — CLI Safe Mode
# ==============================================================================


def test_cli_safe_mode_defaults_true_when_no_config_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Launching without --safe-mode and with no saved config keeps Safe Mode ON."""
    from plasmaforge.main import main

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    config_mod._GLOBAL_CONFIG = None

    observed_safe_mode: list[bool] = []

    def fake_create_app(qt_argv):
        observed_safe_mode.append(config_mod.get_config().safe_mode)
        return MagicMock(), MagicMock()

    with patch("plasmaforge.main.create_application", side_effect=fake_create_app):
        rc = main(["--offscreen"])

    assert rc == 0
    assert observed_safe_mode == [True]


def test_cli_safe_mode_flag_overrides_saved_live_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit --safe-mode overrides a previously saved safe_mode=false config."""
    from plasmaforge.main import main

    cfg_root = tmp_path / "cfg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg_root))
    cfg_file = cfg_root / "plasmaforge" / "config.json"
    config_mod.save_config(config_mod.AppConfig(safe_mode=False, dry_run=False), cfg_file)
    config_mod._GLOBAL_CONFIG = None

    observed: list[tuple[bool, bool]] = []

    def fake_create_app(qt_argv):
        cfg = config_mod.get_config()
        observed.append((cfg.safe_mode, cfg.dry_run))
        return MagicMock(), MagicMock()

    with patch("plasmaforge.main.create_application", side_effect=fake_create_app):
        rc = main(["--safe-mode", "--offscreen"])

    assert rc == 0
    assert observed == [(True, True)]


# ==============================================================================
# Task 5 — Headless Diagnostics (Without PySide6)
# ==============================================================================


def test_system_info_reports_not_installed_when_pyside6_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing PySide6 reports 'Not installed' instead of misleading '6.x'."""
    real_import = builtins.__import__

    def blocking_import(name, *args, **kwargs):
        if name == "PySide6" or name.startswith("PySide6."):
            raise ImportError("Simulated missing PySide6")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocking_import)
    info = get_system_info()
    assert info.qt_version == "Not installed"
    assert info.qt_version != "6.x"

    report = format_diagnostics_report(info)
    assert "Qt Version (PySide6)   : Not installed" in report
    assert "SAFE MODE ONLY" in report
    assert "PySide6/Qt GUI runtime: Not installed" in report


def test_diagnostics_cli_runs_without_pyside6_in_subprocess() -> None:
    """run.py --diagnostics succeeds without importing PySide6."""
    # Use a subprocess that injects a meta_path finder blocking PySide6
    code = (
        "import importlib.abc, runpy, sys\n"
        "class BlockPySide6(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname == 'PySide6' or fullname.startswith('PySide6.'):\n"
        "            raise ImportError('Blocked for headless test')\n"
        "        return None\n"
        "sys.meta_path.insert(0, BlockPySide6())\n"
        "sys.argv = ['run.py', '--diagnostics']\n"
        "runpy.run_path('run.py', run_name='__main__')\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    assert res.returncode == 0, res.stderr
    assert "PlasmaForge — Read-Only KDE Plasma 6 Environment Diagnostics" in res.stdout
    assert "Qt Version (PySide6)   : Not installed" in res.stdout


# ==============================================================================
# Task 6 — Restore Safety Policy
# ==============================================================================


def _make_config_and_snapshot(tmp_path: Path, filename: str, original: str, mutated: str):
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    target = cfg_dir / filename
    target.write_text(original, encoding="utf-8")

    bm = BackupManager(backup_root=tmp_path / "snapshots", source_config_dir=cfg_dir)
    meta = bm.create_snapshot("Initial Baseline")

    target.write_text(mutated, encoding="utf-8")
    return cfg_dir, target, bm, meta


def test_color_scheme_restore_backup_respects_safe_mode_and_confirmation(tmp_path: Path) -> None:
    cfg_dir, kdeglobals, bm, meta = _make_config_and_snapshot(
        tmp_path, "kdeglobals", "[General]\nColorScheme=Orig\n", "[General]\nColorScheme=Mod\n"
    )
    applier = KdeColorSchemeApplier(
        backup_manager=bm,
        safe_mode=True,
        source_config_dir=cfg_dir,
        tool_binary="/usr/bin/plasma-apply-colorscheme",
    )

    # Safe Mode: simulated only, no disk write, no subprocess
    with patch("subprocess.run") as mock_run:
        ok, msg = applier.restore_backup(meta.id, target_scheme_id="Orig", confirmed=True)
    assert ok is True
    assert "Safe Mode active" in msg
    assert kdeglobals.read_text(encoding="utf-8") == "[General]\nColorScheme=Mod\n"
    mock_run.assert_not_called()

    # Live Mode without confirmation: rejected, no disk write
    applier.safe_mode = False
    ok_unconf, msg_unconf = applier.restore_backup(meta.id, confirmed=False)
    assert ok_unconf is False
    assert "confirmation" in msg_unconf.lower()
    assert kdeglobals.read_text(encoding="utf-8") == "[General]\nColorScheme=Mod\n"

    # Live Mode with explicit confirmation: restores cleanly
    ok_live, _ = applier.restore_backup(meta.id, confirmed=True)
    assert ok_live is True
    assert kdeglobals.read_text(encoding="utf-8") == "[General]\nColorScheme=Orig\n"


def test_global_theme_restore_backup_respects_safe_mode_and_confirmation(tmp_path: Path) -> None:
    cfg_dir, kdeglobals, bm, meta = _make_config_and_snapshot(
        tmp_path,
        "kdeglobals",
        "[KDE]\nLookAndFeelPackage=org.kde.breeze.desktop\n",
        "[KDE]\nLookAndFeelPackage=org.kde.modified.desktop\n",
    )
    applier = GlobalThemeApplier(
        backup_manager=bm,
        safe_mode=True,
        source_config_dir=cfg_dir,
        tool_binary="/usr/bin/plasma-apply-lookandfeel",
    )

    with patch.object(applier, "_execute_apply_command") as mock_exec:
        ok, msg = applier.restore_backup(meta.id, target_theme_id="org.kde.breeze.desktop", confirmed=True)
    assert ok is True
    assert "Safe Mode active" in msg
    assert "modified" in kdeglobals.read_text(encoding="utf-8")
    mock_exec.assert_not_called()

    applier.safe_mode = False
    ok_unconf, msg_unconf = applier.restore_backup(meta.id, confirmed=False)
    assert ok_unconf is False
    assert "confirmation" in msg_unconf.lower()
    assert "modified" in kdeglobals.read_text(encoding="utf-8")


def test_controllers_block_restore_when_safe_mode_is_active(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from plasmaforge.controllers.backup_controller import BackupController
    from plasmaforge.controllers.desktop_controller import DesktopController
    from plasmaforge.controllers.theme_controller import ThemeController

    cfg_dir, kdeglobals, bm, meta = _make_config_and_snapshot(
        tmp_path, "kdeglobals", "[General]\nColorScheme=Orig\n", "[General]\nColorScheme=Mod\n"
    )

    # 1. ThemeController.restorePreviousScheme blocked in Safe Mode
    theme_ctrl = ThemeController()
    theme_ctrl._applier.backup_manager = bm
    theme_ctrl._applier.source_config_dir = cfg_dir
    theme_ctrl._last_backup_id = meta.id
    theme_ctrl._previous_scheme_id = "Orig"
    theme_events = []
    theme_ctrl.restoreFinished.connect(lambda ok, msg: theme_events.append((ok, msg)))
    monkeypatch.setattr(
        "plasmaforge.controllers.theme_controller.get_config",
        lambda: MagicMock(safe_mode=True),
    )
    theme_ctrl.restorePreviousScheme()
    assert theme_events and theme_events[0][0] is False
    assert "Safe Mode" in theme_events[0][1]
    assert theme_ctrl._last_backup_id == meta.id
    assert kdeglobals.read_text(encoding="utf-8") == "[General]\nColorScheme=Mod\n"

    # 2. DesktopController.restorePreviousLayout blocked in Safe Mode
    desk_ctrl = DesktopController()
    desk_ctrl._applier.backup_manager = bm
    desk_ctrl._applier.safety_engine.backup_manager = bm
    desk_ctrl._applier.safety_engine.source_config_dir = cfg_dir
    desk_ctrl._last_backup_id = meta.id
    desk_events = []
    desk_ctrl.restoreFinished.connect(lambda ok, msg: desk_events.append((ok, msg)))
    monkeypatch.setattr(
        "plasmaforge.controllers.desktop_controller.get_config",
        lambda: MagicMock(safe_mode=True),
    )
    desk_ctrl.restorePreviousLayout()
    assert desk_events and desk_events[0][0] is False
    assert "Safe Mode" in desk_events[0][1]
    assert desk_ctrl._last_backup_id == meta.id

    # 3. BackupController.confirmRestore cancelled if Safe Mode re-enabled while modal open
    bkp_ctrl = BackupController()
    bkp_ctrl._manager = bm
    bkp_ctrl._safety_engine.backup_manager = bm
    bkp_ctrl._safety_engine.source_config_dir = cfg_dir
    bkp_ctrl._restore_target_id = meta.id
    bkp_ctrl._show_restore_confirm_dialog = True
    monkeypatch.setattr(
        "plasmaforge.controllers.backup_controller.get_config",
        lambda: MagicMock(safe_mode=True),
    )
    assert bkp_ctrl.confirmRestore() is False
    assert kdeglobals.read_text(encoding="utf-8") == "[General]\nColorScheme=Mod\n"


def test_automatic_rollback_still_recovers_failed_live_transaction(tmp_path: Path) -> None:
    """Automatic rollback inside a failed live transaction continues to work."""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    kdeglobals = cfg_dir / "kdeglobals"
    kdeglobals.write_text("[General]\nColorScheme=Original\n", encoding="utf-8")

    bm = BackupManager(backup_root=tmp_path / "snapshots", source_config_dir=cfg_dir)
    engine = TransactionalSafetyEngine(backup_manager=bm, safe_mode=False, source_config_dir=cfg_dir)

    def failing_apply():
        kdeglobals.write_text("[General]\nColorScheme=Broken\n", encoding="utf-8")
        return False, "Simulated apply failure"

    op = ApplyOperation(
        id="test_fail",
        title="Simulated Failing Apply",
        description="Tests rollback",
        affected_files=["kdeglobals"],
        diff_preview="",
        apply_fn=failing_apply,
    )
    res = engine.execute(op, confirmed=True)
    assert res.success is False
    assert res.rolled_back is True
    assert kdeglobals.read_text(encoding="utf-8") == "[General]\nColorScheme=Original\n"


# ==============================================================================
# Phase 10.2 — Real Arch Linux / KDE Plasma 6 Regression Tests
# ==============================================================================


def test_safe_mode_dry_run_never_invokes_plasmashell_when_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Safe Mode dry run must not invoke plasmashell --version even when installed."""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "kdeglobals").write_text("[General]\nColorScheme=BreezeDark\n", encoding="utf-8")

    schemes_dir = tmp_path / "color-schemes"
    schemes_dir.mkdir()
    (schemes_dir / "NordicTest.colors").write_text(
        "[General]\nName=Nordic Test\n\n[Colors:Window]\nBackgroundNormal=46,52,64\n",
        encoding="utf-8",
    )

    bm = BackupManager(backup_root=tmp_path / "snapshots", source_config_dir=cfg_dir)
    applier = KdeColorSchemeApplier(
        backup_manager=bm,
        safe_mode=True,
        source_config_dir=cfg_dir,
        tool_binary="",
    )
    applier.scheme_dirs = [schemes_dir]

    # Simulate plasmashell being installed on Arch Linux
    monkeypatch.setattr("shutil.which", lambda cmd: f"/usr/bin/{cmd}" if cmd == "plasmashell" else None)

    with patch("subprocess.run") as mock_run:
        res = applier.apply_scheme("NordicTest")

    mock_run.assert_not_called()
    assert res.success is True
    assert res.is_dry_run is True
    assert "Safe Mode active" in res.message


def test_color_scheme_already_active_message_includes_safe_mode_when_safe(tmp_path: Path) -> None:
    """Idempotent already-active result preserves Safe Mode messaging contract."""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "kdeglobals").write_text("[General]\nColorScheme=BreezeDark\n", encoding="utf-8")

    schemes_dir = tmp_path / "color-schemes"
    schemes_dir.mkdir()
    (schemes_dir / "BreezeDark.colors").write_text(
        "[General]\nName=Breeze Dark\n", encoding="utf-8"
    )

    bm = BackupManager(backup_root=tmp_path / "snapshots", source_config_dir=cfg_dir)
    applier = KdeColorSchemeApplier(backup_manager=bm, safe_mode=True, source_config_dir=cfg_dir)
    applier.scheme_dirs = [schemes_dir]

    res_safe = applier.apply_scheme("BreezeDark", force_safe_mode=True)
    assert res_safe.success is True
    assert res_safe.is_dry_run is True
    assert "Safe Mode active" in res_safe.message
    assert "already set as the active theme" in res_safe.message

    applier.safe_mode = False
    res_live = applier.apply_scheme("BreezeDark")
    assert res_live.success is True
    assert res_live.is_dry_run is False
    assert "Safe Mode" not in res_live.message
    assert "already set as the active theme" in res_live.message


def test_desktop_controller_select_panel_edits_matching_draft_not_unrelated_live_panel(
    qapp, tmp_path: Path
) -> None:
    """Selecting containment '47' must edit draft top_panel '47', not fall back to an unrelated bottom live panel."""
    from plasmaforge.controllers.desktop_controller import DesktopController
    from plasmaforge.core.desktop_inspector import (
        DesktopLayoutInspector,
        DetectedPanelInfo,
        LiveDesktopState,
    )
    from plasmaforge.core.desktop_layout import DesktopLayoutApplier
    from plasmaforge.core.kde_panel_editor import KdePanelLiveEditor

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    appletsrc = cfg_dir / "plasma-org.kde.plasma.desktop-appletsrc"
    appletsrc.write_text(
        "[Containments][47]\nplugin=org.kde.panel\nlocation=3\nthickness=32\nvisibility=0\n\n"
        "[Containments][61]\nplugin=org.kde.panel\nlocation=4\nthickness=48\nvisibility=2\n",
        encoding="utf-8",
    )

    mock_editor = MagicMock(spec=KdePanelLiveEditor)
    mock_editor.is_live_dbus_supported.return_value = False
    applier = DesktopLayoutApplier(
        backup_manager=BackupManager(backup_root=tmp_path / "snaps", source_config_dir=cfg_dir),
        safe_mode=True,
        source_config_dir=cfg_dir,
        live_editor=mock_editor,
    )

    # Simulate a live inspector returning an unrelated bottom panel #99 (like a real desktop)
    fake_inspector = MagicMock(spec=DesktopLayoutInspector)
    fake_inspector.inspect_desktop.return_value = LiveDesktopState(
        timestamp="2026-01-01T00:00:00+00:00",
        plasma_version="6.8.4",
        session_type="wayland",
        distribution="Arch Linux",
        displays=[],
        panels=[
            DetectedPanelInfo(
                id="p_99", containment_id="99", position="bottom", thickness=44, visibility="always_visible"
            )
        ],
    )

    ctrl = DesktopController(applier=applier, inspector=fake_inspector)
    ctrl.selectPanel("47")
    ctrl.setSelectedPanelThickness(52)

    assert ctrl._draft_layout.top_panel.thickness == 52
    assert ctrl._draft_layout.dock.thickness == 48


def test_read_only_live_dbus_tests_require_opt_in_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """All real KDE D-Bus tests skip unless PLASMAFORGE_LIVE_KDE_TESTS=1 is set."""
    from tests.test_e2e_desktop_validation import (
        test_live_desktop_containment_enumeration_without_mutation,
    )
    from tests.test_kde_plasma6_integration import (
        test_real_kde_plasma6_read_only_environment_probe,
    )

    monkeypatch.delenv("PLASMAFORGE_LIVE_KDE_TESTS", raising=False)
    for fn in (
        test_live_desktop_containment_enumeration_without_mutation,
        test_real_kde_plasma6_read_only_environment_probe,
    ):
        with pytest.raises(pytest.skip.Exception) as exc_info:
            fn()
        assert "PLASMAFORGE_LIVE_KDE_TESTS=1" in str(exc_info.value)


# ==============================================================================
# Phase 10.2.1 — Authoritative kdeglobals_path & ThemeController.refresh()
# ==============================================================================


def test_detect_active_color_scheme_explicit_path_is_authoritative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit kdeglobals_path must not fall through to plasma-apply-colorscheme or kreadconfig6."""
    from plasmaforge.core.themes import detect_active_color_scheme

    monkeypatch.setattr("shutil.which", lambda cmd: f"/usr/bin/{cmd}")
    fake_proc = MagicMock(stdout="You have the following color schemes:\n * HostTheme (current color scheme)\n")

    with patch("subprocess.run", return_value=fake_proc) as mock_run:
        # 1. Explicit file with ColorScheme
        cfg_file = tmp_path / "kdeglobals"
        cfg_file.write_text("[General]\nColorScheme=IsolatedDark\n", encoding="utf-8")
        assert detect_active_color_scheme(cfg_file) == "IsolatedDark"
        mock_run.assert_not_called()

        # 2. Explicit file with only LookAndFeelPackage
        cfg_laf = tmp_path / "kdeglobals_laf"
        cfg_laf.write_text("[KDE]\nLookAndFeelPackage=org.example.custom\n", encoding="utf-8")
        assert detect_active_color_scheme(cfg_laf) == "org.example.custom"
        mock_run.assert_not_called()

        # 3. Explicit missing file returns "" without invoking host CLI
        assert detect_active_color_scheme(tmp_path / "missing_kdeglobals") == ""
        mock_run.assert_not_called()

        # 4. Explicit empty file returns "" without invoking host CLI
        cfg_empty = tmp_path / "empty_kdeglobals"
        cfg_empty.write_text("", encoding="utf-8")
        assert detect_active_color_scheme(cfg_empty) == ""
        mock_run.assert_not_called()

        # 5. Normal production mode (kdeglobals_path=None) preserves host CLI fallback
        assert detect_active_color_scheme(None) == "HostTheme"
        mock_run.assert_called_once()


def test_theme_controller_refresh_uses_inspector_kdeglobals_path(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ThemeController.refresh() must use inspector.get_active_scheme_id() instead of querying host CLI."""
    from plasmaforge.controllers.theme_controller import ThemeController

    xdg_data = tmp_path / "share"
    schemes_dir = xdg_data / "color-schemes"
    schemes_dir.mkdir(parents=True)
    (schemes_dir / "AlphaTheme.colors").write_text("[General]\nName=Alpha Theme\n", encoding="utf-8")
    (schemes_dir / "BetaTheme.colors").write_text("[General]\nName=Beta Theme\n", encoding="utf-8")

    cfg_file = tmp_path / "kdeglobals"
    cfg_file.write_text("[General]\nColorScheme=AlphaTheme\n", encoding="utf-8")

    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))
    # Simulate a live KDE host reporting a completely different active theme via CLI
    monkeypatch.setattr("shutil.which", lambda cmd: f"/usr/bin/{cmd}")
    fake_proc = MagicMock(stdout=" * LiveHostTheme (current color scheme)\n")

    ctrl = ThemeController(storage_dir=tmp_path / "presets")
    ctrl._inspector.kdeglobals_path = cfg_file
    with patch("subprocess.run", return_value=fake_proc) as mock_run:
        ctrl.refresh()

    assert ctrl.activeSchemeId == "AlphaTheme"
    mock_run.assert_not_called()


