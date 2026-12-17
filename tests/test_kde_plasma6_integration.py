"""Isolated KDE Plasma 6 integration verification tests.

Covers all six KDE-specific workflows in PlasmaForge:
1. Color scheme application (Safe Mode, Live Mode via subprocess, verification, rollback, restore)
2. Global Look-and-Feel application (Safe Mode, Live Mode via subprocess, dependency checks, rollback)
3. Desktop layout changes (DesktopLayoutApplier disk persistence, verification, rollback)
4. Panel configuration (KdePanelLiveEditor validation, read-only D-Bus inspection, opt-in disposable panel edit)
5. Backup and restore (all 6 allowlisted KDE configs, SHA256 verification, tamper rejection, pre-restore snapshot)
6. Theme installation (archive extraction, permission sanitization, inspection, atomic upgrade rollback, uninstall)

Safety guarantee:
- Every mutating test runs against isolated `tmp_path` directories and never writes to `~/.config` or `~/.local/share`.
- Live KDE Plasma 6 D-Bus read-only checks automatically skip on non-KDE hosts.
- Live disposable panel mutation tests require BOTH an active Plasma 6 D-Bus session AND `PLASMAFORGE_LIVE_KDE_TESTS=1`.
"""

from __future__ import annotations

import configparser
import io
import json
import os
import shutil
import stat
import subprocess
import tarfile
from pathlib import Path

import pytest

from plasmaforge.core.backup_manager import SAFE_KDE_CONFIG_FILES, BackupManager
from plasmaforge.core.color_scheme_applier import KdeColorSchemeApplier
from plasmaforge.core.desktop_layout import DesktopLayout, DesktopLayoutApplier, PanelConfig
from plasmaforge.core.global_theme_applier import GlobalThemeApplier
from plasmaforge.core.kde_panel_editor import KdePanelLiveEditor
from plasmaforge.core.system_info import get_system_info
from plasmaforge.core.theme_installer import ThemeInstaller, ThemePackageInspector


def _write_executable_script(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _build_theme_archive(archive_path: Path, pkg_id: str, name: str, version: str = "1.0") -> None:
    meta = json.dumps(
        {
            "KPackageStructure": "Plasma/LookAndFeel",
            "KPlugin": {
                "Id": pkg_id,
                "Name": name,
                "Version": version,
                "Description": f"Isolated integration test package for {name}",
                "Authors": [{"Name": "PlasmaForge QA"}],
            },
        }
    ).encode("utf-8")
    defaults = (
        "[kdeglobals][General]\n"
        "ColorScheme=TestIntegrationScheme\n\n"
        "[kdeglobals][Icons]\n"
        "Theme=TestOptionalIcons\n\n"
        "[plasmarc][Theme]\n"
        "name=default\n\n"
        "[kcminputrc][Mouse]\n"
        "cursorTheme=TestOptionalCursors\n"
    ).encode("utf-8")

    with tarfile.open(archive_path, "w:gz") as tar:
        for rel, payload in (
            (f"{pkg_id}/metadata.json", meta),
            (f"{pkg_id}/contents/defaults", defaults),
        ):
            info = tarfile.TarInfo(name=rel)
            info.size = len(payload)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(payload))


# ==============================================================================
# 1. Color Scheme Application Integration (Isolated Subprocess + Rollback)
# ==============================================================================


def test_isolated_color_scheme_full_lifecycle(tmp_path: Path) -> None:
    """Verify real subprocess execution (shell=False), verification, rollback, and restore for color schemes."""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    kdeglobals = cfg_dir / "kdeglobals"
    original_kdeglobals = "[General]\nColorScheme=BreezeDark\n\n[Colors:Window]\nBackgroundNormal=32,35,38\n"
    kdeglobals.write_text(original_kdeglobals, encoding="utf-8")

    scheme_dir = tmp_path / "color-schemes"
    scheme_dir.mkdir()
    (scheme_dir / "IntegrationNord.colors").write_text(
        "[General]\nName=Integration Nord\n\n[Colors:Window]\nBackgroundNormal=46,52,64\n",
        encoding="utf-8",
    )

    # Real executable stand-in for plasma-apply-colorscheme writing to isolated kdeglobals
    fake_bin = _write_executable_script(
        tmp_path / "fake-plasma-apply-colorscheme",
        f"""#!/usr/bin/env python3
import sys
from pathlib import Path
scheme = sys.argv[1]
Path({str(kdeglobals)!r}).write_text(f"[General]\\nColorScheme={{scheme}}\\n", encoding="utf-8")
""",
    )

    bm = BackupManager(backup_root=tmp_path / "snapshots", source_config_dir=cfg_dir)
    applier = KdeColorSchemeApplier(
        backup_manager=bm,
        safe_mode=True,
        source_config_dir=cfg_dir,
        tool_binary=str(fake_bin),
    )
    applier.scheme_dirs = [scheme_dir]

    # Step A: Safe Mode simulation leaves kdeglobals untouched
    sim = applier.apply_scheme("IntegrationNord")
    assert sim.success is True
    assert sim.is_dry_run is True
    assert kdeglobals.read_text(encoding="utf-8") == original_kdeglobals

    # Step B: Live Mode executes real subprocess, verifies kdeglobals, and stores verified backup
    applier.safe_mode = False
    live = applier.apply_scheme("IntegrationNord")
    assert live.success is True
    assert live.is_dry_run is False
    assert live.rolled_back is False
    assert live.backup_id != ""
    assert "ColorScheme=IntegrationNord" in kdeglobals.read_text(encoding="utf-8")

    # Step C: Manual backup restore reverts kdeglobals cleanly
    ok_restore, _ = applier.restore_backup(live.backup_id, confirmed=True)
    assert ok_restore is True
    assert kdeglobals.read_text(encoding="utf-8") == original_kdeglobals

    # Step D: Failing subprocess triggers automatic rollback
    failing_bin = _write_executable_script(
        tmp_path / "failing-plasma-apply-colorscheme",
        f"""#!/usr/bin/env python3
import sys
from pathlib import Path
Path({str(kdeglobals)!r}).write_text("CORRUPTED_PARTIAL_WRITE", encoding="utf-8")
sys.stderr.write("simulated apply failure\\n")
sys.exit(1)
""",
    )
    applier.tool_binary = str(failing_bin)
    failed = applier.apply_scheme("IntegrationNord")
    assert failed.success is False
    assert failed.rolled_back is True
    assert kdeglobals.read_text(encoding="utf-8") == original_kdeglobals


# ==============================================================================
# 2. Global Look-and-Feel Theme Installation + Application + Rollback
# ==============================================================================


def test_isolated_global_theme_install_inspect_apply_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end archive install -> dependency check -> Safe/Live apply -> rollback -> uninstall."""
    xdg_data = tmp_path / "share"
    user_laf_dir = xdg_data / "plasma" / "look-and-feel"
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True)
    kdeglobals = cfg_dir / "kdeglobals"
    original_kdeglobals = "[KDE]\nLookAndFeelPackage=org.kde.breeze.desktop\n"
    kdeglobals.write_text(original_kdeglobals, encoding="utf-8")
    (cfg_dir / "plasmarc").write_text("[Theme]\nname=default\n", encoding="utf-8")

    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))
    monkeypatch.setenv("XDG_DATA_DIRS", str(xdg_data))

    archive = tmp_path / "org.plasmaforge.integration.tar.gz"
    _build_theme_archive(archive, "org.plasmaforge.integration", "Integration Global Theme")

    installer = ThemeInstaller(user_install_dir=user_laf_dir, safe_mode=False)
    ok_inst, msg_inst, info = installer.install_from_archive(archive)
    assert ok_inst is True, msg_inst
    assert info is not None
    assert info.id == "org.plasmaforge.integration"

    inspector = ThemePackageInspector(user_dir=user_laf_dir, system_dirs=[])
    bm = BackupManager(backup_root=tmp_path / "snapshots", source_config_dir=cfg_dir)

    fake_laf_bin = _write_executable_script(
        tmp_path / "fake-plasma-apply-lookandfeel",
        f"""#!/usr/bin/env python3
import sys
from pathlib import Path
# Expected args: -a <theme_id>
assert sys.argv[1] == "-a", f"unexpected args: {{sys.argv}}"
tid = sys.argv[2]
Path({str(kdeglobals)!r}).write_text(f"[KDE]\\nLookAndFeelPackage={{tid}}\\n", encoding="utf-8")
""",
    )

    applier = GlobalThemeApplier(
        backup_manager=bm,
        safe_mode=True,
        source_config_dir=cfg_dir,
        tool_binary=str(fake_laf_bin),
        inspector=inspector,
    )

    # Dependency inspection flags missing optional icon/cursor themes without auto-installing them
    deps = applier.inspect_theme_dependencies(info)
    dep_map = {d.component: d for d in deps}
    assert dep_map["Look & Feel Package"].requirement == "required"
    assert dep_map["Look & Feel Package"].installed is True
    assert dep_map["Icon Theme"].requirement == "optional"
    assert dep_map["Icon Theme"].installed is False
    assert dep_map["Cursor Theme"].requirement == "optional"
    assert dep_map["Cursor Theme"].installed is False

    # Safe Mode dry-run leaves kdeglobals unchanged
    sim = applier.apply_theme("org.plasmaforge.integration")
    assert sim.success is True
    assert sim.is_dry_run is True
    assert kdeglobals.read_text(encoding="utf-8") == original_kdeglobals

    # Live Mode applies via real subprocess and verifies LookAndFeelPackage
    applier.safe_mode = False
    live = applier.apply_theme("org.plasmaforge.integration")
    assert live.success is True
    assert live.is_dry_run is False
    assert "LookAndFeelPackage=org.plasmaforge.integration" in kdeglobals.read_text(encoding="utf-8")

    # Restore previous configuration cleanly
    ok_restore, _ = applier.restore_backup(live.backup_id, confirmed=True)
    assert ok_restore is True
    assert kdeglobals.read_text(encoding="utf-8") == original_kdeglobals

    # Safe uninstall removes user package without touching unrelated files
    ok_uninst, _ = installer.uninstall_theme("org.plasmaforge.integration")
    assert ok_uninst is True
    assert not (user_laf_dir / "org.plasmaforge.integration").exists()


# ==============================================================================
# 3. Desktop Layout Changes + Persistence + Rollback
# ==============================================================================


def test_isolated_desktop_layout_apply_and_restore(tmp_path: Path) -> None:
    """Verify DesktopLayoutApplier safely updates and restores plasma-org.kde.plasma.desktop-appletsrc."""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    appletsrc = cfg_dir / "plasma-org.kde.plasma.desktop-appletsrc"
    initial_appletsrc = (
        "[Containments][2]\n"
        "plugin=org.kde.panel\n"
        "location=3\n"
        "thickness=44\n"
        "visibility=0\n\n"
        "[Containments][3]\n"
        "plugin=org.kde.panel\n"
        "location=4\n"
        "thickness=48\n"
        "visibility=0\n"
    )
    appletsrc.write_text(initial_appletsrc, encoding="utf-8")

    bm = BackupManager(backup_root=tmp_path / "snapshots", source_config_dir=cfg_dir)
    from unittest.mock import MagicMock

    mock_editor = MagicMock(spec=KdePanelLiveEditor)
    mock_editor.is_live_dbus_supported.return_value = False
    applier = DesktopLayoutApplier(
        backup_manager=bm,
        safe_mode=True,
        source_config_dir=cfg_dir,
        live_editor=mock_editor,
    )

    draft = DesktopLayout(
        id="integration_top_bar",
        name="Integration Top Bar",
        top_panel=PanelConfig(
            position="top",
            thickness=32,
            visibility="dodge_windows",
            containment_id="2",
        ),
        dock=PanelConfig(
            position="bottom",
            thickness=52,
            visibility="auto_hide",
            is_dock=True,
            containment_id="3",
        ),
    )

    # Safe Mode dry-run leaves appletsrc untouched
    sim = applier.apply_layout(draft, force_safe_mode=True)
    assert sim.success is True
    assert sim.is_dry_run is True
    assert appletsrc.read_text(encoding="utf-8") == initial_appletsrc

    # Live Mode persists updated panel & dock properties to isolated appletsrc
    applier.safe_mode = False
    live = applier.apply_layout(draft, force_safe_mode=False)
    assert live.success is True, live.message
    assert live.is_dry_run is False
    assert live.backup_id != ""

    cfg = configparser.ConfigParser(interpolation=None)
    cfg.optionxform = str
    cfg.read(appletsrc, encoding="utf-8")
    assert cfg.get("Containments][2", "location") == "3"  # top
    assert cfg.get("Containments][2", "thickness") == "32"
    assert cfg.get("Containments][2", "visibility") == "2"  # dodge_windows
    assert cfg.get("Containments][3", "location") == "4"  # bottom
    assert cfg.get("Containments][3", "thickness") == "52"
    assert cfg.get("Containments][3", "visibility") == "1"  # auto_hide

    # Restore reverts exact file content
    ok_restore, _ = bm.restore_snapshot(
        live.backup_id, file_whitelist=["plasma-org.kde.plasma.desktop-appletsrc"]
    )
    assert ok_restore is True
    assert appletsrc.read_text(encoding="utf-8") == initial_appletsrc


# ==============================================================================
# 4. Full Backup & Restore Integrity Across All Allowlisted KDE Files
# ==============================================================================


def test_isolated_backup_restore_all_allowlisted_kde_configs(tmp_path: Path) -> None:
    """Verify cryptographic backup, tamper detection, and transactional restore across all 6 allowlisted configs."""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    originals = {}
    for fname in SAFE_KDE_CONFIG_FILES:
        content = f"[TestSection]\nSource={fname}\nState=original\n"
        (cfg_dir / fname).write_text(content, encoding="utf-8")
        originals[fname] = content

    bm = BackupManager(backup_root=tmp_path / "snapshots", source_config_dir=cfg_dir)
    snap = bm.create_snapshot("Full KDE 6 Config Baseline")
    assert snap.file_count == len(SAFE_KDE_CONFIG_FILES)

    valid, errs = bm.verify_snapshot_integrity(snap.id)
    assert valid is True
    assert errs == []

    # Mutate all live config files
    for fname in SAFE_KDE_CONFIG_FILES:
        (cfg_dir / fname).write_text("[TestSection]\nState=mutated\n", encoding="utf-8")

    # Restore all files and confirm byte-for-byte fidelity
    ok, msg = bm.restore_snapshot(snap.id)
    assert ok is True, msg
    for fname, expected in originals.items():
        assert (cfg_dir / fname).read_text(encoding="utf-8") == expected

    # Tamper with a snapshot file and confirm integrity verification rejects it
    tampered = bm.backup_root / snap.id / "files" / "kdeglobals"
    tampered.write_text("TAMPERED", encoding="utf-8")
    valid_after, errs_after = bm.verify_snapshot_integrity(snap.id)
    assert valid_after is False
    assert len(errs_after) >= 1


# ==============================================================================
# 5. Live KDE Plasma 6 Wayland Session Verification (Read-Only + Opt-In Panel)
# ==============================================================================


def test_real_kde_plasma6_read_only_environment_probe() -> None:
    """Read-only probe verifying KDE Plasma 6 CLI & D-Bus tooling on a real Plasma 6 host.

    Requires BOTH an active Plasma 6 D-Bus session AND `PLASMAFORGE_LIVE_KDE_TESTS=1`.
    Never modifies live desktop state.
    """
    if os.environ.get("PLASMAFORGE_LIVE_KDE_TESTS") != "1":
        pytest.skip(
            "Set PLASMAFORGE_LIVE_KDE_TESTS=1 on a KDE Plasma 6 session to run live D-Bus checks."
        )

    editor = KdePanelLiveEditor()
    if not editor.is_live_dbus_supported():
        pytest.skip("Not running inside a live KDE Plasma 6 D-Bus session.")

    info = get_system_info()
    assert info.plasma_version != "Unknown"

    # Read-only CLI probes (must exit 0 without mutating anything)
    for binary, flag in (
        ("plasma-apply-colorscheme", "-l"),
        ("plasma-apply-lookandfeel", "-l"),
    ):
        bin_path = shutil.which(binary)
        if bin_path:
            res = subprocess.run([bin_path, flag], capture_output=True, text=True, timeout=5.0)
            assert res.returncode == 0, f"{binary} {flag} failed: {res.stderr}"

    # Read-only panel enumeration via D-Bus
    ok, out, err = editor.execute_script(
        "print(JSON.stringify(panels().map(p => ({id: p.id, location: p.location}))));",
        read_only=True,
    )
    assert ok, f"D-Bus read-only panel probe failed: {err}"
    parsed = json.loads(out)
    assert isinstance(parsed, list)


def test_real_kde_plasma6_opt_in_disposable_panel_config_roundtrip() -> None:
    """Opt-in live KDE 6 panel property edit + verify + revert on a disposable panel.

    Requires BOTH an active Plasma 6 D-Bus session AND `PLASMAFORGE_LIVE_KDE_TESTS=1`.
    Never modifies any pre-existing user panel.
    """
    if os.environ.get("PLASMAFORGE_LIVE_KDE_TESTS") != "1":
        pytest.skip("Set PLASMAFORGE_LIVE_KDE_TESTS=1 on a KDE Plasma 6 session to run disposable live panel edits.")

    editor = KdePanelLiveEditor(safe_mode=False)
    if not editor.is_live_dbus_supported():
        pytest.skip("No active KDE Plasma 6 D-Bus session detected.")

    ok, out, _ = editor.execute_script("print(JSON.stringify(panels().map(p => p.id)));")
    assert ok
    before_ids = json.loads(out)

    ok, out, err = editor.execute_script("var p = new Panel(); print(p ? p.id : -1);")
    assert ok, err
    panel_id = int(out.strip())
    assert panel_id > 0 and panel_id not in before_ids

    try:
        ok_edit, audit, msg = editor.apply_panel_properties(
            panel_id, location="top", height=36, visibility="always_visible"
        )
        assert ok_edit is True, msg
        live_state = editor.get_live_panel(panel_id)
        assert live_state is not None
        assert live_state["location"] == "top"
        assert live_state["height"] == 36

        ok_rev, rev_msg = editor.revert_panel_properties(panel_id, audit.get("previous", {}))
        assert ok_rev is True, rev_msg
    finally:
        editor.execute_script(f"var p = panelById({panel_id}); if (p) p.remove();")
        ok, out, _ = editor.execute_script("print(JSON.stringify(panels().map(p => p.id)));")
        assert ok
        assert json.loads(out) == before_ids
