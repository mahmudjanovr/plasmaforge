"""Phase 11.2 comprehensive regression tests for full safety hardening.

All tests run strictly inside tmp_path with mocks/fakes and never touch real
KDE configuration files or execute live D-Bus mutations.
"""

from __future__ import annotations

import json
import os
import stat
import tarfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from plasmaforge.controllers.backup_controller import BackupController
from plasmaforge.controllers.settings_controller import SettingsController
from plasmaforge.core import config as config_mod
from plasmaforge.core.adapter_boundary import (
    ConfigChange,
    ConfigChangeSet,
    SafetyViolationError,
    SandboxAdapter,
)
from plasmaforge.core.backup_manager import (
    BackupManager,
    atomic_copy_file,
)
from plasmaforge.core.color_scheme_applier import KdeColorSchemeApplier
from plasmaforge.core.desktop_layout import DesktopLayout, DesktopLayoutApplier, PanelConfig
from plasmaforge.core.global_theme_applier import GlobalThemeApplier
from plasmaforge.core.kde_panel_editor import KdePanelLiveEditor
from plasmaforge.core.kde_widget_placer import KdeWidgetPlacer
from plasmaforge.core.system_info import SystemInfo
from plasmaforge.core.theme_installer import ThemeInstaller
from plasmaforge.core.transaction import (
    ApplyOperation,
    TransactionalSafetyEngine,
    TransactionState,
)


def _make_ready_system_info(tmp_path: Path) -> SystemInfo:
    return SystemInfo(
        plasma_version="6.8.4",
        frameworks_version="6.33.0",
        qt_version="6.12.1",
        session_type="wayland",
        desktop_environment="KDE",
        distribution="Arch Linux",
        kernel_version="6.12.0",
        architecture="x86_64",
        active_look_and_feel="org.kde.breezedark.desktop",
        active_font="Inter",
        active_fixed_font="JetBrains Mono",
        tools_available={
            "plasmashell": True,
            "plasma-apply-colorscheme": True,
            "plasma-apply-lookandfeel": True,
            "kwriteconfig6": True,
            "kreadconfig6": True,
            "qdbus6": True,
        },
        is_plasma_6=True,
        safe_mode_active=True,
        dbus_available=True,
        plasmashell_dbus_ready=True,
        config_root=str(tmp_path / "config"),
        config_files_present={"kdeglobals": True},
    )


def _setup_bm(tmp_path: Path) -> tuple[BackupManager, Path, Path]:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    snap_dir = tmp_path / "snapshots"
    bm = BackupManager(backup_root=snap_dir, source_config_dir=cfg_dir)
    return bm, cfg_dir, snap_dir


# ==============================================================================
# 1. BackupManager Tests
# ==============================================================================


def test_bm_rejects_snapshot_source_symlink(tmp_path: Path) -> None:
    bm, cfg_dir, snap_dir = _setup_bm(tmp_path)
    secret = tmp_path / "outside_secret.txt"
    secret.write_text("TOP_SECRET", encoding="utf-8")
    (cfg_dir / "kdeglobals").symlink_to(secret)

    with pytest.raises(ValueError, match="symlink"):
        bm.create_snapshot("Should Fail")

    assert list(snap_dir.iterdir()) == []


def test_bm_rejects_restore_destination_symlink(tmp_path: Path) -> None:
    bm, cfg_dir, _ = _setup_bm(tmp_path)
    kde = cfg_dir / "kdeglobals"
    kde.write_text("[General]\nColorScheme=Orig\n", encoding="utf-8")
    meta = bm.create_snapshot("Good")

    outside = tmp_path / "outside_target.txt"
    outside.write_text("DO_NOT_OVERWRITE", encoding="utf-8")
    kde.unlink()
    kde.symlink_to(outside)

    ok, msg = bm.restore_snapshot(meta.id)
    assert ok is False
    assert "symbolic link" in msg.lower()
    assert outside.read_text(encoding="utf-8") == "DO_NOT_OVERWRITE"


def test_bm_rejects_snapshot_id_path_traversal(tmp_path: Path) -> None:
    bm, _, _ = _setup_bm(tmp_path)
    for bad in ("../escape", "/etc/passwd", "a/b", "a\\b", "snap..1", ""):
        ok, _, _ = bm.get_snapshot_path(bad)
        assert ok is False
        ok_r, _ = bm.restore_snapshot(bad)
        assert ok_r is False
        ok_d, _ = bm.delete_snapshot(bad)
        assert ok_d is False


def test_bm_rejects_manifest_path_traversal_and_allowlist_violation(tmp_path: Path) -> None:
    bm, cfg_dir, snap_dir = _setup_bm(tmp_path)
    (cfg_dir / "kdeglobals").write_text("ok", encoding="utf-8")
    meta = bm.create_snapshot("Base")
    manifest_path = snap_dir / meta.id / "manifest.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))

    # Path traversal in manifest entry name
    data["files"][0]["name"] = "../kdeglobals"
    manifest_path.write_text(json.dumps(data), encoding="utf-8")
    valid, errors = bm.verify_snapshot_integrity(meta.id)
    assert valid is False
    assert any("not allowed" in e for e in errors)

    # Disallowed filename in manifest
    data["files"][0]["name"] = "bashrc"
    manifest_path.write_text(json.dumps(data), encoding="utf-8")
    valid2, errors2 = bm.verify_snapshot_integrity(meta.id)
    assert valid2 is False
    assert any("not allowed" in e for e in errors2)


def test_bm_rejects_manifest_hash_size_count_total_duplicates_and_extra_files(tmp_path: Path) -> None:
    bm, cfg_dir, snap_dir = _setup_bm(tmp_path)
    (cfg_dir / "kdeglobals").write_text("abcd", encoding="utf-8")
    meta = bm.create_snapshot("Base")
    manifest_path = snap_dir / meta.id / "manifest.json"
    orig_data = json.loads(manifest_path.read_text(encoding="utf-8"))

    # Hash mismatch (same length)
    d = json.loads(json.dumps(orig_data))
    d["files"][0]["sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(d), encoding="utf-8")
    ok, errs = bm.verify_snapshot_integrity(meta.id)
    assert ok is False and any("hash mismatch" in e for e in errs)

    # Size mismatch
    d = json.loads(json.dumps(orig_data))
    d["files"][0]["size_bytes"] = 999
    manifest_path.write_text(json.dumps(d), encoding="utf-8")
    ok, errs = bm.verify_snapshot_integrity(meta.id)
    assert ok is False and any("Size mismatch" in e for e in errs)

    # file_count mismatch
    d = json.loads(json.dumps(orig_data))
    d["file_count"] = 5
    manifest_path.write_text(json.dumps(d), encoding="utf-8")
    ok, errs = bm.verify_snapshot_integrity(meta.id)
    assert ok is False and any("file_count mismatch" in e for e in errs)

    # Duplicate manifest entries
    d = json.loads(json.dumps(orig_data))
    d["files"].append(dict(d["files"][0]))
    d["file_count"] = 2
    manifest_path.write_text(json.dumps(d), encoding="utf-8")
    ok, errs = bm.verify_snapshot_integrity(meta.id)
    assert ok is False and any("Duplicate manifest entry" in e for e in errs)

    # Invalid hash format / bad types
    d = json.loads(json.dumps(orig_data))
    d["files"][0]["sha256"] = "not-a-sha256"
    manifest_path.write_text(json.dumps(d), encoding="utf-8")
    ok, errs = bm.verify_snapshot_integrity(meta.id)
    assert ok is False and any("SHA256" in e for e in errs)

    # Restore valid manifest, add unexpected extra file
    manifest_path.write_text(json.dumps(orig_data), encoding="utf-8")
    (snap_dir / meta.id / "files" / "evil.txt").write_text("x", encoding="utf-8")
    ok, errs = bm.verify_snapshot_integrity(meta.id)
    assert ok is False and any("Unexpected extra file" in e for e in errs)


def test_bm_staging_interrupted_and_permission_error_cleanup(tmp_path: Path) -> None:
    bm, cfg_dir, snap_dir = _setup_bm(tmp_path)
    (cfg_dir / "kdeglobals").write_text("data", encoding="utf-8")
    (cfg_dir / "plasmarc").write_text("data2", encoding="utf-8")

    # Interrupted during atomic_write_text (manifest)
    with patch("plasmaforge.core.backup_manager.atomic_write_text", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            bm.create_snapshot("Interrupted")
    assert list(snap_dir.iterdir()) == []
    assert bm.list_snapshots() == []

    # PermissionError during copy
    with patch("plasmaforge.core.backup_manager.atomic_copy_file", side_effect=PermissionError("denied")):
        with pytest.raises(PermissionError, match="denied"):
            bm.create_snapshot("PermErr")
    assert list(snap_dir.iterdir()) == []


def test_bm_protected_snapshot_id_whitespace_bypass_blocked(tmp_path: Path) -> None:
    bm, cfg_dir, snap_dir = _setup_bm(tmp_path)
    (cfg_dir / "kdeglobals").write_text("ok", encoding="utf-8")
    meta = bm.create_snapshot("Protected")

    ok, msg = bm.delete_snapshot(f"  {meta.id}  ", protected_ids={meta.id})
    assert ok is False
    assert "protected" in msg.lower()
    assert (snap_dir / meta.id).is_dir()

    ok2, msg2 = bm.delete_snapshot(meta.id, protected_ids={f" {meta.id}\t"})
    assert ok2 is False
    assert "protected" in msg2.lower()


def test_bm_respects_xdg_env_vars(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    xdg_cfg = tmp_path / "xdg_cfg"
    xdg_data = tmp_path / "xdg_data"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_cfg))
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))

    bm = BackupManager()
    assert bm.source_config_dir == xdg_cfg
    assert bm.backup_root == xdg_data / "plasmaforge" / "snapshots"


# ==============================================================================
# 2. Transaction Tests
# ==============================================================================


def test_transaction_rollback_removes_newly_created_files(tmp_path: Path) -> None:
    bm, cfg_dir, _ = _setup_bm(tmp_path)
    engine = TransactionalSafetyEngine(backup_manager=bm, safe_mode=False, source_config_dir=cfg_dir)
    new_file = cfg_dir / "kwinrc"
    assert not new_file.exists()

    def failing_apply():
        new_file.write_text("[Compositing]\nEnabled=true\n", encoding="utf-8")
        return False, "Simulated crash after creating kwinrc"

    op = ApplyOperation(
        id="create_kwinrc",
        title="Create kwinrc",
        description="Test cleanup",
        affected_files=["kwinrc"],
        apply_fn=failing_apply,
    )
    res = engine.execute(op, confirmed=True)
    assert res.success is False
    assert res.state == TransactionState.ROLLED_BACK
    assert res.rolled_back is True
    assert not new_file.exists()


def test_transaction_restore_symlink_attack_and_traversal_and_missing_files(tmp_path: Path) -> None:
    bm, cfg_dir, snap_dir = _setup_bm(tmp_path)
    kde = cfg_dir / "kdeglobals"
    kde.write_text("v1", encoding="utf-8")
    meta = bm.create_snapshot("v1")

    engine = TransactionalSafetyEngine(backup_manager=bm, safe_mode=False, source_config_dir=cfg_dir)

    # Path traversal in snap_id
    res_trav = engine.restore_snapshot_transactionally("../etc", confirmed=True)
    assert res_trav.success is False and res_trav.state == TransactionState.ABORTED

    # Symlink attack at destination
    outside = tmp_path / "outside"
    outside.write_text("KEEP", encoding="utf-8")
    kde.unlink()
    kde.symlink_to(outside)
    res_sym = engine.restore_snapshot_transactionally(meta.id, confirmed=True)
    assert res_sym.success is False and res_sym.state == TransactionState.ABORTED
    assert outside.read_text(encoding="utf-8") == "KEEP"
    kde.unlink()
    kde.write_text("v2", encoding="utf-8")

    # Missing destination after restore (post-restore verification catches it)
    bm_real_restore = bm.restore_snapshot

    def vanish_dest(sid, file_whitelist=None):
        if sid == meta.id:
            kde.unlink(missing_ok=True)
            return True, "ok"
        return bm_real_restore(sid, file_whitelist=file_whitelist)

    with patch.object(bm, "restore_snapshot", side_effect=vanish_dest):
        res_missing_dest = engine.restore_snapshot_transactionally(
            meta.id, file_whitelist=["kdeglobals"], confirmed=True
        )
    assert res_missing_dest.success is False
    assert res_missing_dest.state == TransactionState.ROLLED_BACK
    assert kde.read_text(encoding="utf-8") == "v2"

    # Missing snapshot file
    (snap_dir / meta.id / "files" / "kdeglobals").unlink()
    res_missing_snap = engine.restore_snapshot_transactionally(meta.id, confirmed=True)
    assert res_missing_snap.success is False and res_missing_snap.state == TransactionState.ABORTED


def test_atomic_copy_interrupted_leaves_original_intact_and_no_tmp(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dest = tmp_path / "dest"
    src.write_text("NEW_CONTENT", encoding="utf-8")
    dest.write_text("ORIGINAL_CONTENT", encoding="utf-8")

    with patch("os.replace", side_effect=OSError("simulated power loss")):
        with pytest.raises(OSError, match="simulated power loss"):
            atomic_copy_file(src, dest)

    assert dest.read_text(encoding="utf-8") == "ORIGINAL_CONTENT"
    assert [p for p in tmp_path.iterdir() if p.suffix == ".tmp"] == []


# ==============================================================================
# 3. Safe Mode & Settings Tests
# ==============================================================================


def test_force_safe_mode_false_bypass_blocked_everywhere(tmp_path: Path) -> None:
    bm, cfg_dir, _ = _setup_bm(tmp_path)
    (cfg_dir / "kdeglobals").write_text("[General]\nColorScheme=A\n", encoding="utf-8")
    meta = bm.create_snapshot("s")

    # TransactionalSafetyEngine
    engine = TransactionalSafetyEngine(backup_manager=bm, safe_mode=True, source_config_dir=cfg_dir)
    op = ApplyOperation(id="x", title="x", description="x", affected_files=["kdeglobals"])
    res_e = engine.execute(op, confirmed=True, force_safe_mode=False)
    assert res_e.success is False and "cannot bypass" in res_e.message

    res_r = engine.restore_snapshot_transactionally(meta.id, confirmed=True, force_safe_mode=False)
    assert res_r.success is False and "cannot bypass" in res_r.message

    # Appliers
    cs = KdeColorSchemeApplier(backup_manager=bm, safe_mode=True, source_config_dir=cfg_dir)
    assert cs.apply_scheme("A", force_safe_mode=False).success is False

    gt = GlobalThemeApplier(backup_manager=bm, safe_mode=True, source_config_dir=cfg_dir)
    assert gt.apply_theme("org.kde.breeze.desktop", force_safe_mode=False).success is False

    mock_ed = MagicMock(spec=KdePanelLiveEditor)
    mock_ed.is_live_dbus_supported.return_value = False
    dl = DesktopLayoutApplier(backup_manager=bm, safe_mode=True, source_config_dir=cfg_dir, live_editor=mock_ed)
    layout = DesktopLayout(id="l", name="l", top_panel=PanelConfig(position="top"), dock=PanelConfig(position="none"))
    assert dl.apply_layout(layout, force_safe_mode=False).success is False


def test_low_level_mutators_blocked_in_safe_mode(tmp_path: Path) -> None:
    editor = KdePanelLiveEditor(qdbus_bin="/usr/bin/qdbus6", safe_mode=True)
    with patch("subprocess.run") as mock_run:
        ok_s, _, msg_s = editor.execute_script("new Panel();")
        assert ok_s is False and "Safe Mode" in msg_s
        ok_p, _, msg_p = editor.apply_panel_properties("1", height=40)
        assert ok_p is False and "Safe Mode" in msg_p
        ok_rev, msg_rev = editor.revert_panel_properties("1", {"height": 32})
        assert ok_rev is False and "Safe Mode" in msg_rev

        placer = KdeWidgetPlacer(editor=editor)
        add_res = placer.add_widget("1", "org.kde.plasma.panelspacer")
        assert add_res.success is False and "Safe Mode" in add_res.message
        ok_rm, msg_rm = placer.remove_widget("1", 10)
        assert ok_rm is False and "Safe Mode" in msg_rm
        mock_run.assert_not_called()

    installer = ThemeInstaller(user_install_dir=tmp_path / "laf", safe_mode=True)
    dummy_tar = tmp_path / "t.tar.gz"
    dummy_tar.write_bytes(b"")
    ok_i, msg_i, _ = installer.install_from_archive(dummy_tar)
    assert ok_i is False and "Safe Mode" in msg_i
    ok_u, msg_u = installer.uninstall_theme("org.example.theme")
    assert ok_u is False and "Safe Mode" in msg_u


def test_settings_controller_readiness_confirmation_and_dry_run_sync(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_mod._GLOBAL_CONFIG = None
    ctrl = SettingsController()
    assert ctrl.safeMode is True
    assert ctrl.dryRun is True

    # 1. Unconfirmed setSafeMode(False) blocked even if ready
    ready_info = _make_ready_system_info(tmp_path)
    monkeypatch.setattr("plasmaforge.core.system_info.get_system_info", lambda: ready_info)
    assert ctrl.setSafeMode(False) is False
    assert ctrl.safeMode is True and ctrl.dryRun is True

    # 2. confirmEnableLiveMode without requestEnableLiveMode blocked
    assert ctrl.confirmEnableLiveMode() is False
    assert ctrl.safeMode is True

    # 3. Not ready: blocked even with confirmed=True
    not_ready = _make_ready_system_info(tmp_path)
    not_ready.plasmashell_dbus_ready = False
    monkeypatch.setattr("plasmaforge.core.system_info.get_system_info", lambda: not_ready)
    ctrl.requestEnableLiveMode()
    assert ctrl.showLiveModeConfirmDialog is False
    assert len(ctrl.liveModeReadinessIssues) >= 1
    assert ctrl.setSafeMode(False, confirmed=True) is False
    assert ctrl.safeMode is True and ctrl.dryRun is True

    # 4. Ready + explicit request -> confirm enables Live Mode and sets dryRun=False
    monkeypatch.setattr("plasmaforge.core.system_info.get_system_info", lambda: ready_info)
    ctrl.requestEnableLiveMode()
    assert ctrl.showLiveModeConfirmDialog is True
    assert ctrl.confirmEnableLiveMode() is True
    assert ctrl.safeMode is False and ctrl.dryRun is False

    # 5. Switching back to Safe Mode sets dryRun=True
    assert ctrl.setSafeMode(True) is True
    assert ctrl.safeMode is True and ctrl.dryRun is True

    # 6. AppConfig enforces safe_mode=True => dry_run=True
    cfg = config_mod.AppConfig(safe_mode=True, dry_run=False)
    assert cfg.dry_run is True


def test_backup_controller_qml_restore_confirmation_and_safe_delete_blocked(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bm, cfg_dir, _ = _setup_bm(tmp_path)
    kde = cfg_dir / "kdeglobals"
    kde.write_text("v1", encoding="utf-8")
    meta = bm.create_snapshot("v1")
    kde.write_text("v2", encoding="utf-8")

    ctrl = BackupController(backup_manager=bm)
    ctrl._safety_engine.source_config_dir = cfg_dir

    # In Safe Mode, deleteSnapshot is blocked
    monkeypatch.setattr(
        "plasmaforge.controllers.backup_controller.get_config",
        lambda: MagicMock(safe_mode=True),
    )
    assert ctrl.deleteSnapshot(meta.id) is False
    assert ctrl.restoreSnapshot(meta.id, force_safe_mode=False) is False

    # In Live Mode, direct QML call restoreSnapshot(snap_id) without confirmed=True is blocked
    monkeypatch.setattr(
        "plasmaforge.controllers.backup_controller.get_config",
        lambda: MagicMock(safe_mode=False),
    )
    assert ctrl.restoreSnapshot(meta.id) is False
    assert kde.read_text(encoding="utf-8") == "v2"


# ==============================================================================
# 4. SandboxAdapter Tests
# ==============================================================================


def test_sandbox_adapter_containment_and_preview_validation(tmp_path: Path) -> None:
    sb_root = tmp_path / "sb"
    sb_evil = tmp_path / "sb_evil"
    sb_evil.mkdir()
    evil_file = sb_evil / "kdeglobals"
    evil_file.write_text("EVIL", encoding="utf-8")

    adapter = SandboxAdapter(sb_root)

    # Prefix bypass & traversal
    for bad in ("../sb_evil/kdeglobals", "../outside", "/etc/passwd", "a\\b", ""):
        with pytest.raises(SafetyViolationError):
            adapter._resolve_sandbox_file(bad)

    # Symlink escape
    (sb_root / "kdeglobals").symlink_to(evil_file)
    with pytest.raises(SafetyViolationError, match="Symlink"):
        adapter._resolve_sandbox_file("kdeglobals")

    # preview() validates unallowlisted/traversal files without reading
    bad_cs = ConfigChangeSet(
        name="bad",
        description="bad",
        changes=[ConfigChange(file_identifier="../sb_evil/kdeglobals", group="G", key="K", new_value="V")],
    )
    preview_out = adapter.preview(bad_cs)
    assert "VALIDATION FAILED" in preview_out
    assert "EVIL" not in preview_out


# ==============================================================================
# 5. Phase 11.2.1 Remediation Regression Tests (C-1, H-1, H-2, H-3, M-1)
# ==============================================================================


def test_c1_batch_delete_requires_safe_mode_off_and_confirmation(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bm, cfg_dir, snap_dir = _setup_bm(tmp_path)
    (cfg_dir / "kdeglobals").write_text("v1", encoding="utf-8")
    m1 = bm.create_snapshot("s1")
    m2 = bm.create_snapshot("s2")
    ctrl = BackupController(backup_manager=bm)

    # Blocked in Safe Mode (both direct and request)
    monkeypatch.setattr(
        "plasmaforge.controllers.backup_controller.get_config",
        lambda: MagicMock(safe_mode=True),
    )
    assert ctrl.deleteMultipleSnapshots([m1.id, m2.id]) is False
    assert ctrl.deleteMultipleSnapshots([m1.id, m2.id], confirmed=True) is False
    assert ctrl.requestDeleteMultipleSnapshots([m1.id]) is False
    assert (snap_dir / m1.id).is_dir() and (snap_dir / m2.id).is_dir()

    # In Live Mode, direct unconfirmed call is blocked
    monkeypatch.setattr(
        "plasmaforge.controllers.backup_controller.get_config",
        lambda: MagicMock(safe_mode=False),
    )
    assert ctrl.deleteMultipleSnapshots([m1.id]) is False
    assert ctrl.confirmDeleteMultipleSnapshots() is False
    assert (snap_dir / m1.id).is_dir()

    # Protected ID with whitespace cannot be bypassed; partial failure returns False
    ctrl.addProtectedSnapshotId(f" {m2.id} ")
    assert ctrl.requestDeleteMultipleSnapshots([f"  {m1.id}  ", f"  {m2.id}  "]) is True
    assert ctrl.confirmDeleteMultipleSnapshots() is False
    assert not (snap_dir / m1.id).exists()
    assert (snap_dir / m2.id).is_dir()

    # Single-use confirmation consumed
    assert ctrl.confirmDeleteMultipleSnapshots() is False


def test_h1_desktop_layout_applier_restores_editor_safe_mode_on_success_and_failure(
    tmp_path: Path,
) -> None:
    bm, cfg_dir, _ = _setup_bm(tmp_path)
    (cfg_dir / "plasma-org.kde.plasma.desktop-appletsrc").write_text(
        "[Containments][1]\nplugin=org.kde.panel\nlocation=3\nthickness=32\nvisibility=0\n",
        encoding="utf-8",
    )

    editor = KdePanelLiveEditor(qdbus_bin="/usr/bin/qdbus6", safe_mode=None)
    placer = KdeWidgetPlacer(editor=editor, safe_mode=None)
    applier = DesktopLayoutApplier(
        backup_manager=bm,
        safe_mode=False,
        source_config_dir=cfg_dir,
        live_editor=editor,
        widget_placer=placer,
    )
    layout = DesktopLayout(
        id="l1",
        name="L1",
        top_panel=PanelConfig(position="top", thickness=40, visibility="always_visible", containment_id="1"),
        dock=PanelConfig(position="none"),
    )

    # 1. Success path
    with patch.object(editor, "is_live_dbus_supported", return_value=True), \
         patch.object(editor, "apply_panel_properties", return_value=(True, {"previous": {}}, "ok")), \
         patch.object(editor, "verify_panel_properties", return_value=(True, "ok")):
        res = applier.apply_layout(layout)
    assert res.success is True
    assert editor.safe_mode is None
    assert placer.safe_mode is None

    # 2. Failure/exception path
    with patch.object(editor, "is_live_dbus_supported", return_value=True), \
         patch.object(editor, "apply_panel_properties", side_effect=RuntimeError("boom")):
        res_fail = applier.apply_layout(layout)
    assert res_fail.success is False
    assert editor.safe_mode is None
    assert placer.safe_mode is None


def test_h2_confirm_apply_slots_require_pending_single_use_confirmation(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from plasmaforge.controllers.desktop_controller import DesktopController
    from plasmaforge.controllers.store_controller import StoreController
    from plasmaforge.controllers.theme_controller import ThemeController

    # ThemeController
    xdg_data = tmp_path / "share"
    (xdg_data / "color-schemes").mkdir(parents=True)
    (xdg_data / "color-schemes" / "Nord.colors").write_text("[General]\nName=Nord\n", encoding="utf-8")
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))
    t_ctrl = ThemeController(storage_dir=tmp_path / "tpresets")
    t_ctrl.selectScheme(0)
    assert t_ctrl.confirmApplySelected() is False  # no pending request
    t_ctrl.requestApplySelected()
    t_ctrl.cancelApply()
    assert t_ctrl.confirmApplySelected() is False  # cleared on cancel
    t_ctrl.requestApplySelected()
    assert t_ctrl.confirmApplySelected(expected_scheme_id="WRONG") is False  # mismatch & consumed
    assert t_ctrl.confirmApplySelected() is False  # already consumed
    t_ctrl.requestApplySelected()
    assert t_ctrl.confirmApplySelected() is True  # valid (Safe Mode simulation)
    assert t_ctrl.confirmApplySelected() is False  # single-use

    # DesktopController
    bm, cfg_dir, _ = _setup_bm(tmp_path)
    (cfg_dir / "plasma-org.kde.plasma.desktop-appletsrc").write_text(
        "[Containments][1]\nplugin=org.kde.panel\nlocation=3\nthickness=32\nvisibility=0\n",
        encoding="utf-8",
    )
    mock_ed = MagicMock(spec=KdePanelLiveEditor)
    mock_ed.is_live_dbus_supported.return_value = False
    d_applier = DesktopLayoutApplier(backup_manager=bm, safe_mode=True, source_config_dir=cfg_dir, live_editor=mock_ed)
    d_ctrl = DesktopController(applier=d_applier)
    assert d_ctrl.confirmApplyDraft() is False  # no pending request
    d_ctrl.requestApplyDraft()
    assert d_ctrl.confirmApplyDraft(expected_draft_id="other") is False  # mismatch & consumed
    assert d_ctrl.confirmApplyDraft() is False  # already consumed
    d_ctrl.requestApplyDraft()
    assert d_ctrl.confirmApplyDraft() is True  # valid (Safe Mode simulation)
    assert d_ctrl.confirmApplyDraft() is False  # single-use

    # StoreController
    s_ctrl = StoreController()
    assert s_ctrl.confirmApplyTheme() is False
    s_ctrl.requestApplyTheme("nonexistent.theme")
    assert s_ctrl.confirmApplyTheme() is False


def test_h3_theme_installer_symlink_target_exemption_removed_and_download_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    # Create valid minimal tar archive
    archive = tmp_path / "theme.tar.gz"
    meta_bytes = json.dumps({"KPlugin": {"Id": "org.test.sym", "Name": "Sym"}}).encode("utf-8")
    with tarfile.open(archive, "w:gz") as tar:
        ti = tarfile.TarInfo("org.test.sym/metadata.json")
        ti.size = len(meta_bytes)
        tar.addfile(ti, io.BytesIO(meta_bytes))

    # 1. Explicit install dir does NOT exempt from global Safe Mode
    explicit_dir = tmp_path / "explicit_laf"
    installer_default = ThemeInstaller(user_install_dir=explicit_dir)
    monkeypatch.setattr("plasmaforge.core.config.get_config", lambda: MagicMock(safe_mode=True))
    ok, msg, _ = installer_default.install_from_archive(archive)
    assert ok is False and "Safe Mode" in msg

    # 2. download_and_install blocks BEFORE any network call
    with patch.object(installer_default.downloader, "download_to_file") as mock_dl:
        ok_dl, msg_dl, _ = installer_default.download_and_install("https://example.com/t.tar.gz")
    assert ok_dl is False and "Safe Mode" in msg_dl
    mock_dl.assert_not_called()

    # 3. Symlink target_dir rejected via lstat even when safe_mode=False
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    (outside / "keep.txt").write_text("KEEP", encoding="utf-8")
    explicit_dir.mkdir(parents=True, exist_ok=True)
    (explicit_dir / "org.test.sym").symlink_to(outside)

    installer_live = ThemeInstaller(user_install_dir=explicit_dir, safe_mode=False)
    ok_sym, msg_sym, _ = installer_live.install_from_archive(archive)
    assert ok_sym is False and "symbolic link" in msg_sym.lower()
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "KEEP"


def test_m1_snapshot_collision_preserves_empty_dir_and_handles_exhaustion_and_perm(
    tmp_path: Path,
) -> None:
    from datetime import datetime, timezone

    bm, cfg_dir, snap_dir = _setup_bm(tmp_path)
    (cfg_dir / "kdeglobals").write_text("ok", encoding="utf-8")

    fixed_now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=timezone.utc)
    base_dir = snap_dir / "snap_20261217_120000"
    base_dir.mkdir()  # Existing EMPTY directory

    with patch("plasmaforge.core.backup_manager.datetime") as mock_dt:
        mock_dt.now.return_value = fixed_now
        meta = bm.create_snapshot("No overwrite")

    assert meta.id != "snap_20261217_120000"
    assert meta.id.startswith("snap_20261217_120000_")
    assert base_dir.is_dir() and list(base_dir.iterdir()) == []

    # PermissionError fails fast (does not loop 32 times)
    with patch("os.rename", side_effect=PermissionError("read-only")) as mock_ren:
        with pytest.raises(PermissionError):
            bm.create_snapshot("Perm")
    assert mock_ren.call_count == 1
    assert not [p for p in snap_dir.iterdir() if p.name.startswith(".staging_")]

    # Retry exhaustion raises RuntimeError and cleans up staging
    with patch("os.rename", side_effect=OSError(17, "File exists")) as mock_ren2:
        with pytest.raises(RuntimeError, match="Exhausted"):
            bm.create_snapshot("Exhaust")
    assert mock_ren2.call_count == 32
    assert not [p for p in snap_dir.iterdir() if p.name.startswith(".staging_")]


# =============================================================================
# Phase 11.2.2-A — Transaction and Confirmation Safety Regression Tests
# =============================================================================


def test_n2_live_layout_rollback_authorized_checked_and_restored(tmp_path: Path) -> None:
    """N-2: Failed live apply executes scoped rollback even when helper safe_mode=None,
    reports ROLLBACK_FAILED on false return or exception, and restores safe_mode."""
    from unittest.mock import MagicMock

    from plasmaforge.core.backup_manager import BackupManager
    from plasmaforge.core.config import get_config, save_config
    from plasmaforge.core.desktop_layout import DesktopLayout, DesktopLayoutApplier, PanelConfig
    from plasmaforge.core.transaction import TransactionState

    cfg = get_config()
    orig_sm = cfg.safe_mode
    try:
        # Global Safe Mode is ON, while applier is explicitly allowed for this isolated test
        cfg.safe_mode = True
        save_config(cfg)

        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        snap_dir = tmp_path / "snaps"
        (cfg_dir / "plasma-org.kde.plasma.desktop-appletsrc").write_text(
            "[Containments][1]\nplugin=org.kde.panel\nlocation=3\nthickness=32\nvisibility=0\n",
            encoding="utf-8",
        )
        bm = BackupManager(backup_root=snap_dir, source_config_dir=cfg_dir)

        def _make_applier(revert_side_effect=None, remove_side_effect=None):
            observed_editor_sm_in_revert = []
            observed_placer_sm_in_remove = []

            editor = MagicMock()
            editor.safe_mode = None
            editor.is_live_dbus_supported.return_value = True
            editor.apply_panel_properties.return_value = (
                True,
                {"previous": {"location": 3, "height": 32, "visibility": 0}},
                "applied",
            )
            editor.verify_panel_properties.return_value = (False, "live height mismatch")

            def _revert(cid, prev):
                observed_editor_sm_in_revert.append(editor.safe_mode)
                if callable(revert_side_effect):
                    return revert_side_effect(cid, prev)
                return revert_side_effect

            editor.revert_panel_properties.side_effect = _revert

            placer = MagicMock()
            placer.safe_mode = True
            placer.is_supported.return_value = True
            placer.get_containment_widgets.return_value = []
            placer.add_widget.return_value = (True, 99, "org.kde.plasma.kickoff")

            def _remove(cid, aid):
                observed_placer_sm_in_remove.append(placer.safe_mode)
                if callable(remove_side_effect):
                    return remove_side_effect(cid, aid)
                return remove_side_effect

            placer.remove_widget.side_effect = _remove

            applier = DesktopLayoutApplier(
                backup_manager=bm,
                source_config_dir=cfg_dir,
                safe_mode=False,
                live_editor=editor,
                widget_placer=placer,
            )
            return applier, editor, placer, observed_editor_sm_in_revert, observed_placer_sm_in_remove

        layout = DesktopLayout(
            id="test_n2",
            name="Test N2",
            top_panel=PanelConfig(
                position="top",
                thickness=44,
                visibility="always_visible",
                containment_id="1",
                applets=["org.kde.plasma.kickoff"],
            ),
            dock=PanelConfig(position="none", containment_id=None),
        )

        # 1. Successful rollback: helper safe_mode temporarily False during revert, restored after
        applier, editor, placer, obs_e, obs_p = _make_applier(
            revert_side_effect=(True, "reverted"),
            remove_side_effect=(True, "removed"),
        )
        res_ok = applier.apply_layout(layout)
        assert res_ok.success is False
        assert res_ok.state == TransactionState.ROLLED_BACK
        assert res_ok.rolled_back is True
        assert obs_e == [False]
        assert obs_p == [False]
        assert editor.safe_mode is None
        assert placer.safe_mode is True

        # 2. Failed rollback (returns False): must escalate to ROLLBACK_FAILED and preserve errors
        applier, editor, placer, _, _ = _make_applier(
            revert_side_effect=(False, "dbus timeout"),
            remove_side_effect=(True, "removed"),
        )
        res_fail = applier.apply_layout(layout)
        assert res_fail.success is False
        assert res_fail.state == TransactionState.ROLLBACK_FAILED
        assert res_fail.rolled_back is False
        assert "live height mismatch" in res_fail.message
        assert "dbus timeout" in res_fail.message
        assert res_fail.rollback_error and "dbus timeout" in res_fail.rollback_error
        assert editor.safe_mode is None
        assert placer.safe_mode is True

        # 3. Exception during widget removal: must escalate to ROLLBACK_FAILED and restore safe_mode
        def _boom(cid, aid):
            raise RuntimeError("plasmashell crashed")

        applier, editor, placer, _, _ = _make_applier(
            revert_side_effect=(True, "reverted"),
            remove_side_effect=_boom,
        )
        res_exc = applier.apply_layout(layout)
        assert res_exc.success is False
        assert res_exc.state == TransactionState.ROLLBACK_FAILED
        assert res_exc.rolled_back is False
        assert "plasmashell crashed" in res_exc.message
        assert editor.safe_mode is None
        assert placer.safe_mode is True
    finally:
        cfg.safe_mode = orig_sm
        save_config(cfg)


def test_n1_backup_controller_single_delete_confirmation(tmp_path: Path, qapp) -> None:
    """N-1: deleteSnapshot requires confirmed=True, no empty-ID fallback; confirmDelete is single-use."""
    from plasmaforge.controllers.backup_controller import BackupController
    from plasmaforge.core.backup_manager import BackupManager
    from plasmaforge.core.config import get_config, save_config

    cfg = get_config()
    orig_sm = cfg.safe_mode
    try:
        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / "kdeglobals").write_text("[General]\nColorScheme=Breeze\n", encoding="utf-8")
        bm = BackupManager(backup_root=tmp_path / "snaps", source_config_dir=cfg_dir)
        s1 = bm.create_snapshot("One")
        s2 = bm.create_snapshot("Two")

        cfg.safe_mode = False
        save_config(cfg)
        ctrl = BackupController(backup_manager=bm)
        ctrl.selectSnapshot(s1.id)

        # Direct call without confirmation blocked
        assert ctrl.deleteSnapshot(s1.id) is False
        # Empty ID does NOT fall back to _selected_id even when confirmed=True
        assert ctrl.deleteSnapshot("", confirmed=True) is False
        assert ctrl.deleteSnapshot("   ", confirmed=True) is False
        # confirmDelete without pending request blocked
        assert ctrl.confirmDelete() is False
        # confirmDelete with stale _delete_target_id but closed dialog blocked
        ctrl._delete_target_id = s1.id
        ctrl._show_delete_confirm_dialog = False
        assert ctrl.confirmDelete() is False
        assert ctrl.totalSnapshotCount == 2

        # Cancel clears pending state
        ctrl.requestDeleteSnapshot(s1.id)
        assert ctrl.showDeleteConfirmDialog is True
        ctrl.cancelDelete()
        assert ctrl.showDeleteConfirmDialog is False
        assert ctrl.confirmDelete() is False

        # Wrong expected_snap_id rejected and consumes pending state
        ctrl.requestDeleteSnapshot(s1.id)
        assert ctrl.confirmDelete(expected_snap_id=s2.id) is False
        assert ctrl.confirmDelete() is False  # already consumed
        assert ctrl.totalSnapshotCount == 2

        # Safe Mode blocks even with confirmed=True
        cfg.safe_mode = True
        save_config(cfg)
        assert ctrl.deleteSnapshot(s1.id, confirmed=True) is False
        cfg.safe_mode = False
        save_config(cfg)

        # Valid request -> confirm deletes once; replay returns False
        ctrl.requestDeleteSnapshot(s1.id)
        assert ctrl.confirmDelete(expected_snap_id=s1.id) is True
        assert ctrl.confirmDelete() is False
        assert ctrl.totalSnapshotCount == 1
    finally:
        cfg.safe_mode = orig_sm
        save_config(cfg)


def test_h2_desktop_draft_digest_binding_and_store_reentrancy(tmp_path: Path, qapp) -> None:
    """H-2: Any draft mutation between requestApplyDraft and confirmApplyDraft invalidates confirmation;
    StoreController.confirmApplyTheme blocks when _is_applying is True."""
    from unittest.mock import MagicMock

    from plasmaforge.controllers.desktop_controller import DesktopController
    from plasmaforge.controllers.store_controller import StoreController
    from plasmaforge.core.backup_manager import BackupManager
    from plasmaforge.core.config import get_config, save_config
    from plasmaforge.core.desktop_layout import DesktopLayoutApplier

    cfg = get_config()
    orig_sm = cfg.safe_mode
    try:
        cfg.safe_mode = True
        save_config(cfg)

        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / "plasma-org.kde.plasma.desktop-appletsrc").write_text(
            "[Containments][1]\nplugin=org.kde.panel\nlocation=3\nthickness=32\nvisibility=0\n",
            encoding="utf-8",
        )
        bm = BackupManager(backup_root=tmp_path / "snaps", source_config_dir=cfg_dir)
        applier = DesktopLayoutApplier(backup_manager=bm, source_config_dir=cfg_dir, safe_mode=True)
        ctrl = DesktopController(applier=applier)

        # 1. Thickness change invalidates
        ctrl.requestApplyDraft()
        assert ctrl.showConfirmDialog is True
        ctrl.setPanelThickness(48)
        assert ctrl.showConfirmDialog is False
        assert ctrl.confirmApplyDraft() is False

        # 2. Position change invalidates
        ctrl.requestApplyDraft()
        ctrl.setPanelPosition("bottom")
        assert ctrl.confirmApplyDraft() is False

        # 3. Direct attribute mutation (bypassing draftChanged signal) still caught by digest
        ctrl.requestApplyDraft()
        ctrl._draft_layout.top_panel.applets.append("org.kde.plasma.digitalclock")
        assert ctrl.confirmApplyDraft() is False
        assert ctrl.confirmApplyDraft() is False  # consumed

        # 4. Wrong target ID invalidates and consumes
        ctrl.requestApplyDraft()
        assert ctrl.confirmApplyDraft(expected_draft_id="wrong_id") is False
        assert ctrl.confirmApplyDraft() is False

        # 5. Unchanged valid draft succeeds (Safe Mode simulation) and cannot be replayed
        ctrl.requestApplyDraft()
        assert ctrl.confirmApplyDraft(expected_draft_id=ctrl._draft_layout.id) is True
        assert ctrl.confirmApplyDraft() is False

        # 6. StoreController.confirmApplyTheme re-entrancy guard
        s_ctrl = StoreController()
        s_ctrl._show_apply_dialog = True
        s_ctrl._confirm_theme_id = "org.example.theme"
        s_ctrl._is_applying = True
        s_ctrl._executor = MagicMock()
        assert s_ctrl.confirmApplyTheme() is False
        s_ctrl._executor.submit.assert_not_called()
    finally:
        cfg.safe_mode = orig_sm
        save_config(cfg)


def test_n4_theme_installer_overwrite_rollback_rename_boundaries(tmp_path: Path) -> None:
    """N-4: Failing before swap preserves existing theme; failing after swap restores backup;
    backup restore failure surfaces ROLLBACK FAILED."""
    import shutil
    import tarfile

    from plasmaforge.core.theme_installer import ThemeInstaller

    install_dir = tmp_path / "look-and-feel"
    install_dir.mkdir()
    theme_id = "org.example.n4theme"

    # Build a valid minimal Look & Feel archive
    src_pkg = tmp_path / "src" / theme_id
    src_pkg.mkdir(parents=True)
    (src_pkg / "metadata.json").write_text(
        '{"KPlugin": {"Id": "org.example.n4theme", "Name": "N4 Theme New", "Version": "2.0"}}',
        encoding="utf-8",
    )
    (src_pkg / "contents").mkdir()
    (src_pkg / "contents" / "defaults").write_text("[kdeglobals][General]\nColorScheme=New\n", encoding="utf-8")
    archive = tmp_path / "n4theme.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(src_pkg, arcname=theme_id)

    def _seed_existing() -> Path:
        tdir = install_dir / theme_id
        if tdir.exists():
            shutil.rmtree(tdir)
        tdir.mkdir()
        (tdir / "metadata.json").write_text(
            '{"KPlugin": {"Id": "org.example.n4theme", "Name": "N4 Theme Old", "Version": "1.0"}}',
            encoding="utf-8",
        )
        (tdir / "sentinel.txt").write_text("ORIGINAL_V1", encoding="utf-8")
        return tdir

    installer = ThemeInstaller(user_install_dir=install_dir, safe_mode=False)
    orig_os_rename = os.rename

    # 1. Fail on backup os.rename(target_id, backup_name, src_dir_fd=..., dst_dir_fd=...)
    #    -> original theme MUST remain untouched
    tdir = _seed_existing()

    def _fail_backup_rename(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if src == theme_id and str(dst).startswith(".backup_"):
            assert src_dir_fd is not None and dst_dir_fd is not None and src_dir_fd == dst_dir_fd
            raise OSError("simulated backup rename failure")
        return orig_os_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    with patch("os.rename", side_effect=_fail_backup_rename):
        ok, msg, meta = installer.install_from_archive(archive, force_overwrite=True)
    assert ok is False and meta is None
    assert (tdir / "sentinel.txt").read_text(encoding="utf-8") == "ORIGINAL_V1"

    # 2. Fail on swap os.rename(staging_name, target_id, src_dir_fd=..., dst_dir_fd=...)
    #    -> original theme restored from backup via dir_fd-relative rename
    tdir = _seed_existing()

    def _fail_swap_rename(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if str(src).startswith(".staging_") and dst == theme_id:
            assert src_dir_fd is not None and dst_dir_fd is not None and src_dir_fd == dst_dir_fd
            raise OSError("simulated swap failure")
        return orig_os_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    with patch("os.rename", side_effect=_fail_swap_rename):
        ok, msg, meta = installer.install_from_archive(archive, force_overwrite=True)
    assert ok is False and meta is None
    assert "automatically restored" in msg
    assert (tdir / "sentinel.txt").read_text(encoding="utf-8") == "ORIGINAL_V1"

    # 3. Fail on post-install verification -> partial v2 removed, original v1 restored
    tdir = _seed_existing()
    real_verify = installer._verify_installed_package_fd
    verify_calls = {"n": 0}

    def _fail_post_verify(pkg_dir_fd: int, expected_id: str, display_path: Path, is_user: bool = True):
        verify_calls["n"] += 1
        if verify_calls["n"] == 2:
            return None
        return real_verify(pkg_dir_fd, expected_id, display_path, is_user=is_user)

    with patch.object(installer, "_verify_installed_package_fd", side_effect=_fail_post_verify):
        ok, msg, meta = installer.install_from_archive(archive, force_overwrite=True)
    assert ok is False and meta is None
    assert "automatically restored" in msg
    assert (tdir / "sentinel.txt").read_text(encoding="utf-8") == "ORIGINAL_V1"

    # 4. Fail on swap AND fail on backup restore rename -> surfaces ROLLBACK FAILED
    tdir = _seed_existing()

    def _fail_swap_and_restore(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if str(src).startswith(".staging_") and dst == theme_id:
            assert src_dir_fd is not None and dst_dir_fd is not None and src_dir_fd == dst_dir_fd
            raise OSError("swap boom")
        if str(src).startswith(".backup_") and dst == theme_id:
            assert src_dir_fd is not None and dst_dir_fd is not None and src_dir_fd == dst_dir_fd
            raise OSError("restore boom")
        return orig_os_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    with patch("os.rename", side_effect=_fail_swap_and_restore):
        ok, msg, meta = installer.install_from_archive(archive, force_overwrite=True)
    assert ok is False and meta is None
    assert "ROLLBACK FAILED" in msg
    assert "restore boom" in msg


# =============================================================================
# Phase 11.2.2-A.1 — Worker and Mutation Safety Regression Tests
# =============================================================================


def test_n8_store_controller_worker_exception_resets_is_applying(qapp) -> None:
    """N-8: Unexpected exception in apply_theme() emits exactly one failure completion,
    resets _is_applying on GUI thread, preserves exception details, and allows retry."""
    from unittest.mock import MagicMock

    from plasmaforge.controllers.store_controller import StoreController

    ctrl = StoreController()
    completed = []
    ctrl.applyFinished.connect(lambda ok, msg, dry: completed.append((ok, msg, dry)))

    # Run submitted worker synchronously on the test thread for determinism
    class _SyncExecutor:
        def submit(self, fn):
            fn()

    ctrl._executor = _SyncExecutor()
    ctrl._applier = MagicMock()
    ctrl._applier.apply_theme.side_effect = RuntimeError("disk I/O exploded")

    ctrl._show_apply_dialog = True
    ctrl._confirm_theme_id = "org.example.crash"
    assert ctrl.confirmApplyTheme() is True
    qapp.processEvents()

    assert len(completed) == 1
    assert completed[0][0] is False
    assert "RuntimeError" in completed[0][1]
    assert "disk I/O exploded" in completed[0][1]
    assert ctrl._is_applying is False
    assert ctrl._show_apply_dialog is False
    assert ctrl._confirm_theme_id == ""

    # Subsequent theme application succeeds
    ctrl._applier.apply_theme.side_effect = None
    ctrl._applier.apply_theme.return_value = MagicMock(
        success=True, message="Applied cleanly", is_dry_run=True
    )
    ctrl._show_apply_dialog = True
    ctrl._confirm_theme_id = "org.example.ok"
    assert ctrl.confirmApplyTheme() is True
    qapp.processEvents()

    assert len(completed) == 2
    assert completed[1] == (True, "Applied cleanly", True)
    assert ctrl._is_applying is False

    # Executor submission failure also resets _is_applying
    ctrl._executor = MagicMock()
    ctrl._executor.submit.side_effect = RuntimeError("executor shut down")
    ctrl._show_apply_dialog = True
    ctrl._confirm_theme_id = "org.example.pool"
    assert ctrl.confirmApplyTheme() is False
    assert ctrl._is_applying is False
    assert len(completed) == 3
    assert "executor shut down" in completed[2][1]


def test_n9_store_controller_blocks_conflicting_mutations_while_applying(qapp) -> None:
    """N-9: requestApplyTheme, confirmApplyTheme, startInstallTheme, and uninstallTheme
    are all blocked while _is_applying is True, and stale pending state is cleared."""
    from unittest.mock import MagicMock

    from plasmaforge.controllers.store_controller import StoreController

    ctrl = StoreController()
    ctrl._installer = MagicMock()
    ctrl._executor = MagicMock()
    ops = []
    ctrl.operationCompleted.connect(lambda msg, ok: ops.append((msg, ok)))

    ctrl._is_applying = True

    # 1. requestApplyTheme blocked and clears stale pending state
    ctrl._show_apply_dialog = True
    ctrl._confirm_theme_id = "org.example.stale"
    ctrl.requestApplyTheme("org.example.other")
    assert ctrl._show_apply_dialog is False
    assert ctrl._confirm_theme_id == ""
    assert ops[-1][1] is False

    # 2. confirmApplyTheme blocked and clears stale pending state
    ctrl._show_apply_dialog = True
    ctrl._confirm_theme_id = "org.example.stale2"
    assert ctrl.confirmApplyTheme() is False
    assert ctrl._show_apply_dialog is False
    assert ctrl._confirm_theme_id == ""
    ctrl._executor.submit.assert_not_called()

    # 3. startInstallTheme blocked without submitting worker
    ctrl.startInstallTheme("org.example.install")
    assert ctrl._is_downloading is False
    ctrl._executor.submit.assert_not_called()
    assert ops[-1][1] is False

    # 4. uninstallTheme blocked and clears stale pending state without calling installer
    ctrl._show_apply_dialog = True
    ctrl._confirm_theme_id = "org.example.stale3"
    ctrl.uninstallTheme("org.example.remove")
    ctrl._installer.uninstall_theme.assert_not_called()
    assert ctrl._show_apply_dialog is False
    assert ctrl._confirm_theme_id == ""
    assert ops[-1][1] is False

    # Read-only query remains allowed
    assert isinstance(ctrl.isThemeInstalled("org.example.any"), bool)


def test_n1_batch_delete_semantics_empty_partial_total_and_mismatch(tmp_path: Path, qapp) -> None:
    """N-1: Batch deletion returns False on empty input, partial failure, total failure,
    expected batch mismatch, and replay; returns True only on complete deletion."""
    from plasmaforge.controllers.backup_controller import BackupController
    from plasmaforge.core.backup_manager import BackupManager
    from plasmaforge.core.config import get_config, save_config

    cfg = get_config()
    orig_sm = cfg.safe_mode
    try:
        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / "kdeglobals").write_text("[General]\nColorScheme=Breeze\n", encoding="utf-8")
        bm = BackupManager(backup_root=tmp_path / "snaps", source_config_dir=cfg_dir)
        s1 = bm.create_snapshot("S1")
        s2 = bm.create_snapshot("S2")
        s3 = bm.create_snapshot("S3")

        cfg.safe_mode = False
        save_config(cfg)
        ctrl = BackupController(backup_manager=bm)
        events = []
        ctrl.snapshotOperationCompleted.connect(lambda msg, ok: events.append((msg, ok)))

        # 1. Empty input returns False and performs no operation
        assert ctrl.deleteMultipleSnapshots([], confirmed=True) is False
        assert events[-1][1] is False
        assert ctrl.totalSnapshotCount == 3

        # 2. Expected batch mismatch rejected and consumes pending state
        assert ctrl.requestDeleteMultipleSnapshots([s1.id, s2.id]) is True
        assert ctrl.confirmDeleteMultipleSnapshots(expected_snap_ids=[s1.id]) is False
        assert ctrl.confirmDeleteMultipleSnapshots() is False  # consumed
        assert ctrl.totalSnapshotCount == 3

        # 3. Total failure (invalid ID + protected ID) returns False
        ctrl.addProtectedSnapshotId(s3.id)
        assert ctrl.requestDeleteMultipleSnapshots(["../evil", s3.id]) is True
        assert ctrl.confirmDeleteMultipleSnapshots() is False
        assert events[-1][1] is False
        assert ctrl.totalSnapshotCount == 3

        # 4. Partial failure (s1 deleted, s3 protected) returns False with error details
        assert ctrl.requestDeleteMultipleSnapshots([s1.id, s3.id]) is True
        assert ctrl.confirmDeleteMultipleSnapshots(expected_snap_ids=[s1.id, s3.id]) is False
        assert events[-1][1] is False
        assert "1 of 2" in events[-1][0]
        assert s3.id in events[-1][0]
        assert ctrl.totalSnapshotCount == 2

        # 5. Replay returns False
        assert ctrl.confirmDeleteMultipleSnapshots() is False

        # 6. Complete success returns True
        ctrl.removeProtectedSnapshotId(s3.id)
        assert ctrl.requestDeleteMultipleSnapshots([s2.id, s3.id]) is True
        assert ctrl.confirmDeleteMultipleSnapshots(expected_snap_ids=[s2.id, s3.id]) is True
        assert events[-1][1] is True
        assert ctrl.totalSnapshotCount == 0
    finally:
        cfg.safe_mode = orig_sm
        save_config(cfg)


# =============================================================================
# Phase 11.2.2-A.2 — Download & Deletion State-Machine Hardening Tests
# =============================================================================


def test_n1_direct_python_confirmed_true_bypass_blocked(tmp_path: Path, qapp) -> None:
    """N-1: Direct deleteSnapshot/deleteMultipleSnapshots neither delete snapshots nor
    consume pending confirmation state; only confirmDelete/confirmDeleteMultipleSnapshots can."""
    from plasmaforge.controllers.backup_controller import BackupController
    from plasmaforge.core.backup_manager import BackupManager
    from plasmaforge.core.config import get_config, save_config

    cfg = get_config()
    orig_sm = cfg.safe_mode
    try:
        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / "kdeglobals").write_text("[General]\nColorScheme=Breeze\n", encoding="utf-8")
        bm = BackupManager(backup_root=tmp_path / "snaps", source_config_dir=cfg_dir)
        s1 = bm.create_snapshot("One")
        s2 = bm.create_snapshot("Two")
        s3 = bm.create_snapshot("Three")

        cfg.safe_mode = False
        save_config(cfg)
        ctrl = BackupController(backup_manager=bm)

        # Direct Python calls (with or without confirmed=True) fail without pending confirmation
        assert ctrl.deleteSnapshot(s1.id, confirmed=True) is False
        assert ctrl.deleteMultipleSnapshots([s1.id, s2.id], confirmed=True) is False
        assert ctrl.totalSnapshotCount == 3

        # Requesting single deletion followed by direct deleteSnapshot() MUST NOT delete
        # AND MUST NOT consume the pending confirmation state
        ctrl.requestDeleteSnapshot(s1.id)
        assert ctrl.showDeleteConfirmDialog is True
        assert ctrl.deleteSnapshot(s1.id) is False
        assert ctrl.deleteSnapshot(s1.id, confirmed=True) is False
        assert ctrl.deleteSnapshot(s2.id, confirmed=True) is False
        assert ctrl.showDeleteConfirmDialog is True
        assert ctrl.deleteTargetSnapshotId == s1.id
        assert ctrl.totalSnapshotCount == 3

        # Wrong ID in confirmDelete fails and consumes pending state
        assert ctrl.confirmDelete(expected_snap_id=s2.id) is False
        assert ctrl.showDeleteConfirmDialog is False
        assert ctrl.confirmDelete(expected_snap_id=s1.id) is False
        assert ctrl.totalSnapshotCount == 3

        # Valid confirmDelete executes exactly once; replay fails
        ctrl.requestDeleteSnapshot(s1.id)
        assert ctrl.confirmDelete(expected_snap_id=s1.id) is True
        assert ctrl.confirmDelete(expected_snap_id=s1.id) is False
        assert ctrl.totalSnapshotCount == 2

        # Requesting batch deletion followed by direct deleteMultipleSnapshots() MUST NOT
        # delete AND MUST NOT consume the pending batch confirmation state
        assert ctrl.requestDeleteMultipleSnapshots([s2.id, s3.id]) is True
        assert ctrl.deleteMultipleSnapshots([s2.id, s3.id]) is False
        assert ctrl.deleteMultipleSnapshots([s2.id, s3.id], confirmed=True) is False
        assert ctrl.deleteMultipleSnapshots([s2.id], confirmed=True) is False
        assert ctrl._pending_batch_delete_ids == [s2.id, s3.id]
        assert ctrl.totalSnapshotCount == 2

        # Malformed or changed expected_snap_ids in confirmDeleteMultipleSnapshots fails & consumes
        assert ctrl.confirmDeleteMultipleSnapshots(expected_snap_ids=[s2.id, s3.id, ""]) is False
        assert ctrl._pending_batch_delete_ids == []
        assert ctrl.totalSnapshotCount == 2

        # Empty/malformed batch request rejected and clears pending state
        assert ctrl.requestDeleteMultipleSnapshots([s2.id]) is True
        assert ctrl.requestDeleteMultipleSnapshots([s2.id, ""]) is False
        assert ctrl._pending_batch_delete_ids == []
        assert ctrl.requestDeleteMultipleSnapshots([]) is False

        # Safe Mode blocks confirmDelete and clears pending state
        ctrl.requestDeleteSnapshot(s2.id)
        cfg.safe_mode = True
        save_config(cfg)
        assert ctrl.confirmDelete(expected_snap_id=s2.id) is False
        assert ctrl.showDeleteConfirmDialog is False
        assert ctrl.totalSnapshotCount == 2
        cfg.safe_mode = False
        save_config(cfg)

        # Valid confirmDeleteMultipleSnapshots succeeds exactly once; replay fails
        assert ctrl.requestDeleteMultipleSnapshots([s2.id, s3.id]) is True
        assert ctrl.confirmDeleteMultipleSnapshots(expected_snap_ids=[s2.id, s3.id]) is True
        assert ctrl.confirmDeleteMultipleSnapshots(expected_snap_ids=[s2.id, s3.id]) is False
        assert ctrl.totalSnapshotCount == 0
    finally:
        cfg.safe_mode = orig_sm
        save_config(cfg)


def test_n10_store_download_worker_and_executor_exceptions_reset_state(qapp) -> None:
    """N-10: Exceptions in download_and_install() or executor.submit() emit one failure,
    reset _is_downloading on the GUI thread, preserve details, and allow retry."""
    from unittest.mock import MagicMock

    from plasmaforge.controllers.store_controller import StoreController

    ctrl = StoreController()
    ops = []
    ctrl.operationCompleted.connect(lambda msg, ok: ops.append((msg, ok)))

    class _SyncExecutor:
        def submit(self, fn):
            fn()

    ctrl._executor = _SyncExecutor()
    ctrl._selected_theme_data = {
        "id": "org.example.dl",
        "primary_download_url": "https://example.invalid/theme.tar.gz",
        "primary_download_md5": "",
    }
    ctrl._installer = MagicMock()
    ctrl._installer.download_and_install.side_effect = OSError("connection reset")

    ctrl.startInstallTheme("org.example.dl")
    qapp.processEvents()

    assert len(ops) == 1
    assert ops[0][1] is False
    assert "OSError" in ops[0][0]
    assert "connection reset" in ops[0][0]
    assert ctrl._is_downloading is False

    # Retry succeeds after failure
    ctrl._installer.download_and_install.side_effect = None
    ctrl._installer.download_and_install.return_value = (True, "Installed OK", None)
    ctrl.startInstallTheme("org.example.dl")
    qapp.processEvents()

    assert len(ops) == 2
    assert ops[1] == ("Installed OK", True)
    assert ctrl._is_downloading is False

    # Executor submission failure resets _is_downloading
    ctrl._executor = MagicMock()
    ctrl._executor.submit.side_effect = RuntimeError("pool closed")
    ctrl.startInstallTheme("org.example.dl")
    assert ctrl._is_downloading is False
    assert len(ops) == 3
    assert "pool closed" in ops[2][0]


def test_n11_store_cross_operation_concurrency_while_downloading(qapp) -> None:
    """N-11: While _is_downloading is True, requestApplyTheme, confirmApplyTheme,
    uninstallTheme, and startInstallTheme are all blocked and clear stale apply state."""
    from unittest.mock import MagicMock

    from plasmaforge.controllers.store_controller import StoreController

    ctrl = StoreController()
    ctrl._installer = MagicMock()
    ctrl._executor = MagicMock()
    ctrl._is_downloading = True

    # 1. requestApplyTheme
    ctrl._show_apply_dialog = True
    ctrl._confirm_theme_id = "org.example.a"
    ctrl.requestApplyTheme("org.example.b")
    assert ctrl._show_apply_dialog is False and ctrl._confirm_theme_id == ""

    # 2. confirmApplyTheme
    ctrl._show_apply_dialog = True
    ctrl._confirm_theme_id = "org.example.c"
    assert ctrl.confirmApplyTheme() is False
    assert ctrl._show_apply_dialog is False and ctrl._confirm_theme_id == ""
    assert ctrl._is_applying is False
    ctrl._executor.submit.assert_not_called()

    # 3. uninstallTheme
    ctrl._show_apply_dialog = True
    ctrl._confirm_theme_id = "org.example.d"
    ctrl.uninstallTheme("org.example.d")
    ctrl._installer.uninstall_theme.assert_not_called()
    assert ctrl._show_apply_dialog is False and ctrl._confirm_theme_id == ""

    # 4. startInstallTheme (also clears stale apply dialog on conflict)
    ctrl._show_apply_dialog = True
    ctrl._confirm_theme_id = "org.example.e"
    ctrl.startInstallTheme("org.example.e")
    ctrl._executor.submit.assert_not_called()
    assert ctrl._show_apply_dialog is False and ctrl._confirm_theme_id == ""

    # 5. Concurrent startInstallTheme while _is_applying also clears stale apply dialog
    ctrl._is_downloading = False
    ctrl._is_applying = True
    ctrl._show_apply_dialog = True
    ctrl._confirm_theme_id = "org.example.f"
    ctrl.startInstallTheme("org.example.f")
    ctrl._executor.submit.assert_not_called()
    assert ctrl._show_apply_dialog is False and ctrl._confirm_theme_id == ""

    # 6. Read-only operation still works
    assert isinstance(ctrl.isThemeInstalled("org.example.any"), bool)


# =============================================================================
# Phase 11.2.2-A.5.1 — NEW-2 & NEW-3 Path Traversal & Symlink Regression Tests
# =============================================================================


def _build_theme_archive(
    tmp_path: Path,
    archive_name: str,
    folder_name: str,
    metadata_id: str | None = None,
    use_desktop_metadata: bool = False,
) -> Path:
    """Create a minimal Look & Feel tar.gz archive in tmp_path."""
    import json
    import tarfile

    src_root = tmp_path / f"src_{archive_name}"
    pkg_dir = src_root / folder_name
    (pkg_dir / "contents").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "contents" / "defaults").write_text(
        "[kdeglobals][General]\nColorScheme=TestScheme\n",
        encoding="utf-8",
    )

    if use_desktop_metadata:
        lines = [
            "[Desktop Entry]",
            "Name=Malicious Desktop Theme",
            "X-KDE-PluginInfo-Version=1.0",
        ]
        if metadata_id is not None:
            lines.append(f"X-KDE-PluginInfo-Name={metadata_id}")
        (pkg_dir / "metadata.desktop").write_text("\n".join(lines) + "\n", encoding="utf-8")
    else:
        kplugin = {"Name": "Test Theme", "Version": "1.0"}
        if metadata_id is not None:
            kplugin["Id"] = metadata_id
        (pkg_dir / "metadata.json").write_text(
            json.dumps({"KPlugin": kplugin}),
            encoding="utf-8",
        )

    archive_path = tmp_path / f"{archive_name}.tar.gz"
    with tarfile.open(archive_path, "w:gz") as tf:
        tf.add(pkg_dir, arcname=folder_name)
    return archive_path


def _seed_valid_theme(install_dir: Path, theme_id: str = "org.valid.existing") -> Path:
    """Seed an existing valid theme inside an isolated install directory."""
    import json

    theme_dir = install_dir / theme_id
    (theme_dir / "contents").mkdir(parents=True, exist_ok=True)
    (theme_dir / "metadata.json").write_text(
        json.dumps({"KPlugin": {"Id": theme_id, "Name": "Existing Valid Theme", "Version": "1.0"}}),
        encoding="utf-8",
    )
    (theme_dir / "sentinel.txt").write_text("VALID_THEME_INTACT", encoding="utf-8")
    return theme_dir


def test_new2_theme_installer_rejects_dot_traversal_and_malformed_ids_on_uninstall(
    tmp_path: Path,
) -> None:
    """NEW-2: uninstall_theme rejects '.', '..', empty, dot-prefixed, and slash/traversal IDs
    without mutating existing valid themes or sibling directories."""
    from plasmaforge.core.theme_installer import ThemeInstaller

    parent_dir = tmp_path / "plasma"
    install_dir = parent_dir / "look-and-feel"
    install_dir.mkdir(parents=True)
    sibling_dir = parent_dir / "sibling_data"
    sibling_dir.mkdir()
    sibling_sentinel = sibling_dir / "keep.txt"
    sibling_sentinel.write_text("SIBLING_INTACT", encoding="utf-8")

    existing_theme = _seed_valid_theme(install_dir)
    installer = ThemeInstaller(user_install_dir=install_dir, safe_mode=False)

    malicious_ids = [
        ".",
        "..",
        "...",
        "",
        "   ",
        ".hidden",
        ".staging_fake",
        "org.trailing.",
        "org..double",
        "a/b",
        "a\\b",
        "../sibling_data",
        "../../etc",
        "/tmp/absolute",
        "org.valid.existing\n",
        "org.valid.existing\x00",
    ]

    for bad_id in malicious_ids:
        ok, msg = installer.uninstall_theme(bad_id)
        assert ok is False, f"Expected uninstall_theme({bad_id!r}) to be rejected, got: {msg}"
        assert install_dir.is_dir(), f"install_dir removed by {bad_id!r}"
        assert (existing_theme / "sentinel.txt").read_text(encoding="utf-8") == "VALID_THEME_INTACT"
        assert sibling_sentinel.read_text(encoding="utf-8") == "SIBLING_INTACT"
        assert sorted(p.name for p in install_dir.iterdir()) == ["org.valid.existing"]


def test_new2_theme_installer_rejects_malicious_archive_metadata_and_expected_ids(
    tmp_path: Path,
) -> None:
    """NEW-2: install_from_archive rejects malicious archive metadata IDs ('.', '..', traversal,
    leading dot, slashes) in both metadata.json and metadata.desktop, as well as malicious
    expected_id values, without touching existing installations or creating outside targets."""
    from plasmaforge.core.theme_installer import ThemeInstaller

    parent_dir = tmp_path / "plasma"
    install_dir = parent_dir / "look-and-feel"
    install_dir.mkdir(parents=True)
    existing_theme = _seed_valid_theme(install_dir)
    installer = ThemeInstaller(user_install_dir=install_dir, safe_mode=False)

    malicious_meta_ids = [
        ("dot_json", ".", False),
        ("dotdot_json", "..", False),
        ("escape_json", "../escaped_theme", False),
        ("leading_dot_json", ".hidden_theme", False),
        ("slash_json", "org/slash", False),
        ("backslash_json", "org\\slash", False),
        ("double_dot_json", "org..evil", False),
        ("dot_desktop", ".", True),
        ("dotdot_desktop", "..", True),
        ("escape_desktop", "../escaped_desktop", True),
    ]

    for name, bad_meta_id, is_desktop in malicious_meta_ids:
        archive = _build_theme_archive(
            tmp_path,
            archive_name=name,
            folder_name="safe_outer_folder",
            metadata_id=bad_meta_id,
            use_desktop_metadata=is_desktop,
        )
        ok, msg, info = installer.install_from_archive(archive, force_overwrite=True)
        assert ok is False, f"Expected archive with metadata ID {bad_meta_id!r} to fail, got: {msg}"
        assert info is None
        assert (existing_theme / "sentinel.txt").read_text(encoding="utf-8") == "VALID_THEME_INTACT"
        # No staging, backup, or escaped directories created
        assert sorted(p.name for p in install_dir.iterdir()) == ["org.valid.existing"]
        assert sorted(p.name for p in parent_dir.iterdir()) == ["look-and-feel"]

    # Valid archive with malicious expected_id must also be rejected before staging/extraction
    good_archive = _build_theme_archive(
        tmp_path,
        archive_name="good_pkg",
        folder_name="org.example.good",
        metadata_id="org.example.good",
    )
    for bad_expected in [".", "..", "../escape", ".hidden", "a/b", "org.example.good\n"]:
        ok, msg, info = installer.install_from_archive(
            good_archive, expected_id=bad_expected, force_overwrite=True
        )
        assert ok is False, f"Expected expected_id={bad_expected!r} to be rejected, got: {msg}"
        assert info is None
        assert (existing_theme / "sentinel.txt").read_text(encoding="utf-8") == "VALID_THEME_INTACT"
        assert sorted(p.name for p in install_dir.iterdir()) == ["org.valid.existing"]
        assert sorted(p.name for p in parent_dir.iterdir()) == ["look-and-feel"]

    # Sanity check: valid install still succeeds cleanly
    ok_valid, msg_valid, info_valid = installer.install_from_archive(good_archive)
    assert ok_valid is True, f"Valid install failed unexpectedly: {msg_valid}"
    assert info_valid is not None and info_valid.id == "org.example.good"
    assert (install_dir / "org.example.good" / "metadata.json").is_file()
    assert (existing_theme / "sentinel.txt").read_text(encoding="utf-8") == "VALID_THEME_INTACT"


def test_new2_theme_installer_rejects_symlinked_target_and_install_root(tmp_path: Path) -> None:
    """NEW-2: Symlinked targets, symlinked installation roots, and symlinked root ancestors are
    rejected for both install_from_archive and uninstall_theme without mutating external dirs."""
    from plasmaforge.core.theme_installer import ThemeInstaller

    # 1. Symlinked target inside real install_dir
    install_dir = tmp_path / "real_install"
    install_dir.mkdir()
    existing_theme = _seed_valid_theme(install_dir)

    outside_target = tmp_path / "outside_victim"
    outside_target.mkdir()
    outside_sentinel = outside_target / "precious.txt"
    outside_sentinel.write_text("DO_NOT_DELETE", encoding="utf-8")

    symlink_theme = install_dir / "org.symlink.victim"
    symlink_theme.symlink_to(outside_target, target_is_directory=True)

    installer = ThemeInstaller(user_install_dir=install_dir, safe_mode=False)

    # Uninstall symlinked target rejected
    ok_u, msg_u = installer.uninstall_theme("org.symlink.victim")
    assert ok_u is False, f"Expected symlinked target uninstall to fail, got: {msg_u}"
    assert symlink_theme.is_symlink()
    assert outside_sentinel.read_text(encoding="utf-8") == "DO_NOT_DELETE"
    assert (existing_theme / "sentinel.txt").read_text(encoding="utf-8") == "VALID_THEME_INTACT"

    # Install overwriting symlinked target rejected
    archive_sym = _build_theme_archive(
        tmp_path,
        archive_name="sym_target_pkg",
        folder_name="org.symlink.victim",
        metadata_id="org.symlink.victim",
    )
    ok_i, msg_i, info_i = installer.install_from_archive(archive_sym, force_overwrite=True)
    assert ok_i is False and info_i is None, f"Expected install onto symlink target to fail, got: {msg_i}"
    assert symlink_theme.is_symlink()
    assert outside_sentinel.read_text(encoding="utf-8") == "DO_NOT_DELETE"
    assert (existing_theme / "sentinel.txt").read_text(encoding="utf-8") == "VALID_THEME_INTACT"

    # 2. Symlinked installation root
    outside_root = tmp_path / "outside_root"
    outside_root.mkdir()
    outside_theme = _seed_valid_theme(outside_root, theme_id="org.outside.theme")
    symlink_root = tmp_path / "symlink_look_and_feel"
    symlink_root.symlink_to(outside_root, target_is_directory=True)

    sym_root_installer = ThemeInstaller(user_install_dir=symlink_root, safe_mode=False)

    ok_ru, msg_ru = sym_root_installer.uninstall_theme("org.outside.theme")
    assert ok_ru is False, f"Expected uninstall via symlinked root to fail, got: {msg_ru}"
    assert (outside_theme / "sentinel.txt").read_text(encoding="utf-8") == "VALID_THEME_INTACT"

    archive_ok = _build_theme_archive(
        tmp_path,
        archive_name="via_sym_root",
        folder_name="org.new.theme",
        metadata_id="org.new.theme",
    )
    ok_ri, msg_ri, info_ri = sym_root_installer.install_from_archive(archive_ok)
    assert ok_ri is False and info_ri is None, f"Expected install via symlinked root to fail, got: {msg_ri}"
    assert not (outside_root / "org.new.theme").exists()
    assert (outside_theme / "sentinel.txt").read_text(encoding="utf-8") == "VALID_THEME_INTACT"

    # 3. Symlinked ancestor of a not-yet-created installation root
    nested_under_sym = symlink_root / "nested" / "look-and-feel"
    sym_ancestor_installer = ThemeInstaller(user_install_dir=nested_under_sym, safe_mode=False)
    ok_ai, msg_ai, info_ai = sym_ancestor_installer.install_from_archive(archive_ok)
    assert ok_ai is False and info_ai is None, f"Expected install under symlinked ancestor to fail, got: {msg_ai}"
    assert not (outside_root / "nested").exists()


def test_new3_layout_preset_deletion_blocks_traversal_and_symlinks(tmp_path: Path, qapp) -> None:
    """NEW-3: LayoutPresetManager.delete_preset and DesktopController.deleteCustomPreset block
    traversal, absolute paths, dot IDs, symlinked preset files, and symlinked storage roots,
    while preserving valid custom preset deletion."""
    from plasmaforge.controllers.desktop_controller import DesktopController
    from plasmaforge.core.backup_manager import BackupManager
    from plasmaforge.core.desktop_layout import DesktopLayoutApplier
    from plasmaforge.core.layout_presets import LayoutPreset, LayoutPresetManager

    # Directory layout:
    # tmp_path / "target.json"  <-- external target two levels above storage_dir
    # tmp_path / "a" / "presets"  <-- storage_dir
    external_target = tmp_path / "target.json"
    external_target.write_text('{"secret": "DO_NOT_DELETE"}', encoding="utf-8")

    storage_dir = tmp_path / "a" / "presets"
    storage_dir.mkdir(parents=True)
    mgr = LayoutPresetManager(storage_dir=storage_dir)

    # Create a valid custom preset
    valid_preset = LayoutPreset(id="valid_layout_preset", name="Valid Layout", description="Test")
    ok_save, save_msg = mgr.save_preset(valid_preset)
    assert ok_save is True, save_msg
    assert (storage_dir / "valid_layout_preset.json").is_file()

    # Symlinked preset file inside storage_dir pointing to external_target
    sym_preset_file = storage_dir / "sym_preset.json"
    sym_preset_file.symlink_to(external_target)

    abs_without_ext = str(external_target.with_suffix(""))
    bad_ids = [
        "../../target",
        "../target",
        abs_without_ext,
        "/etc/passwd",
        ".",
        "..",
        "",
        "   ",
        ".hidden",
        "nested/preset",
        "nested\\preset",
        "valid_layout_preset\n",
        "sym_preset",
    ]

    for bad_id in bad_ids:
        ok, msg = mgr.delete_preset(bad_id)
        assert ok is False, f"Expected LayoutPresetManager.delete_preset({bad_id!r}) to fail, got: {msg}"
        assert external_target.read_text(encoding="utf-8") == '{"secret": "DO_NOT_DELETE"}'
        assert sym_preset_file.is_symlink()
        assert (storage_dir / "valid_layout_preset.json").is_file()

    # Controller-level defense-in-depth via DesktopController.deleteCustomPreset
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    bm = BackupManager(backup_root=tmp_path / "snaps", source_config_dir=cfg_dir)
    applier = DesktopLayoutApplier(backup_manager=bm, source_config_dir=cfg_dir, safe_mode=True)
    ctrl = DesktopController(applier=applier, preset_manager=mgr)

    for bad_id in bad_ids:
        assert ctrl.deleteCustomPreset(bad_id) is False, f"Controller allowed direct delete for {bad_id!r}"
        assert ctrl.requestDeleteCustomPreset(bad_id) is False, f"Controller allowed requestDelete for {bad_id!r}"
        assert ctrl.showPresetDeleteDialog is False
        assert external_target.read_text(encoding="utf-8") == '{"secret": "DO_NOT_DELETE"}'
        assert sym_preset_file.is_symlink()
        assert (storage_dir / "valid_layout_preset.json").is_file()

    # Direct unconfirmed deletion via controller is blocked; two-step confirmation works cleanly
    assert ctrl.deleteCustomPreset("valid_layout_preset") is False
    assert (storage_dir / "valid_layout_preset.json").is_file()
    assert ctrl.requestDeleteCustomPreset("valid_layout_preset") is True
    assert ctrl.showPresetDeleteDialog is True
    assert ctrl.confirmDeleteCustomPreset("valid_layout_preset") is True
    assert ctrl.showPresetDeleteDialog is False
    assert not (storage_dir / "valid_layout_preset.json").exists()
    assert external_target.read_text(encoding="utf-8") == '{"secret": "DO_NOT_DELETE"}'

    # Symlinked storage root rejected
    outside_dir = tmp_path / "outside_presets"
    outside_dir.mkdir()
    outside_preset_file = outside_dir / "victim_preset.json"
    outside_preset_file.write_text('{"id": "victim_preset", "name": "Victim"}', encoding="utf-8")
    sym_storage_dir = tmp_path / "sym_layout_storage"
    sym_storage_dir.symlink_to(outside_dir, target_is_directory=True)

    sym_mgr = LayoutPresetManager(storage_dir=sym_storage_dir)
    ok_sr, msg_sr = sym_mgr.delete_preset("victim_preset")
    assert ok_sr is False, f"Expected symlinked storage root deletion to fail, got: {msg_sr}"
    assert outside_preset_file.is_file()


def test_new3_theme_preset_deletion_blocks_traversal_and_symlinks(tmp_path: Path, qapp) -> None:
    """NEW-3: ThemePresetManager.delete_preset and ThemeController preset deletion block
    traversal, absolute paths, dot IDs, symlinked preset files, and symlinked storage roots,
    while preserving valid custom theme preset deletion."""
    from plasmaforge.controllers.theme_controller import ThemeController
    from plasmaforge.core.theme_presets import ThemePreset, ThemePresetManager

    external_target = tmp_path / "target.json"
    external_target.write_text('{"secret": "THEME_DO_NOT_DELETE"}', encoding="utf-8")

    storage_dir = tmp_path / "b" / "theme_presets"
    storage_dir.mkdir(parents=True)
    mgr = ThemePresetManager(storage_dir=storage_dir)

    valid_preset = ThemePreset(id="valid_theme_preset", name="Valid Theme Preset")
    ok_save, save_msg = mgr.save_preset(valid_preset)
    assert ok_save is True, save_msg
    assert (storage_dir / "valid_theme_preset.json").is_file()

    # Symlinked preset file inside storage_dir pointing to external_target
    sym_preset_file = storage_dir / "sym_theme.json"
    sym_preset_file.symlink_to(external_target)

    abs_without_ext = str(external_target.with_suffix(""))
    bad_ids = [
        "../../target",
        "../target",
        abs_without_ext,
        "/etc/passwd",
        ".",
        "..",
        "",
        "   ",
        ".hidden",
        "nested/theme",
        "nested\\theme",
        "valid_theme_preset\n",
        "sym_theme",
    ]

    for bad_id in bad_ids:
        ok, msg = mgr.delete_preset(bad_id)
        assert ok is False, f"Expected ThemePresetManager.delete_preset({bad_id!r}) to fail, got: {msg}"
        assert external_target.read_text(encoding="utf-8") == '{"secret": "THEME_DO_NOT_DELETE"}'
        assert sym_preset_file.is_symlink()
        assert (storage_dir / "valid_theme_preset.json").is_file()

    # ThemeController flow rejects malicious IDs and never opens confirmation dialog
    ctrl = ThemeController(storage_dir=storage_dir)
    for bad_id in bad_ids:
        ctrl.requestDeletePreset(bad_id)
        assert ctrl.showPresetDeleteDialog is False
        assert ctrl.confirmDeletePreset() is False
        assert external_target.read_text(encoding="utf-8") == '{"secret": "THEME_DO_NOT_DELETE"}'

    # Direct tampered target_id on confirmDeletePreset without valid ID or open dialog is blocked
    ctrl._show_preset_delete_dialog = True
    ctrl._delete_target_preset_id = "../../target"
    assert ctrl.confirmDeletePreset() is False
    assert external_target.read_text(encoding="utf-8") == '{"secret": "THEME_DO_NOT_DELETE"}'

    # Valid two-step deletion via ThemeController works cleanly
    ctrl.requestDeletePreset("valid_theme_preset")
    assert ctrl.showPresetDeleteDialog is True
    assert ctrl.confirmDeletePreset() is True
    assert not (storage_dir / "valid_theme_preset.json").exists()
    assert external_target.read_text(encoding="utf-8") == '{"secret": "THEME_DO_NOT_DELETE"}'

    # Symlinked storage root rejected
    outside_dir = tmp_path / "outside_theme_presets"
    outside_dir.mkdir()
    outside_preset_file = outside_dir / "victim_theme.json"
    outside_preset_file.write_text('{"id": "victim_theme", "name": "Victim"}', encoding="utf-8")
    sym_storage_dir = tmp_path / "sym_theme_storage"
    sym_storage_dir.symlink_to(outside_dir, target_is_directory=True)

    sym_mgr = ThemePresetManager(storage_dir=sym_storage_dir)
    ok_sr, msg_sr = sym_mgr.delete_preset("victim_theme")
    assert ok_sr is False, f"Expected symlinked theme storage root deletion to fail, got: {msg_sr}"
    assert outside_preset_file.is_file()


# ==============================================================================
# Phase 11.2.2-A.5.1b — F-1 through F-7 Isolated Security Regression Tests
# ==============================================================================


def _build_valid_theme_tar(archive_path: Path, pkg_id: str, extra_content: str = "v1") -> Path:
    """Create a valid minimal KDE Look-and-Feel tar.gz archive inside tmp_path."""
    import io

    meta = json.dumps(
        {"KPlugin": {"Id": pkg_id, "Name": f"Theme {pkg_id}", "Version": "1.0"}},
        indent=2,
    ).encode("utf-8")
    marker = extra_content.encode("utf-8")

    with tarfile.open(archive_path, "w:gz") as tf:
        d = tarfile.TarInfo(name=pkg_id)
        d.type = tarfile.DIRTYPE
        d.mode = 0o755
        tf.addfile(d)

        mi = tarfile.TarInfo(name=f"{pkg_id}/metadata.json")
        mi.size = len(meta)
        mi.mode = 0o644
        tf.addfile(mi, io.BytesIO(meta))

        ci = tarfile.TarInfo(name=f"{pkg_id}/contents_marker.txt")
        ci.size = len(marker)
        ci.mode = 0o644
        tf.addfile(ci, io.BytesIO(marker))
    return archive_path


def test_f1_safe_extract_blocks_chained_symlinks_hardlinks_devices_fifos_and_traversal(
    tmp_path: Path,
) -> None:
    """F-1: Member-by-member safe_extract_archive rejects chained symlinks, single symlinks,
    hardlinks, FIFOs, char/block devices, absolute paths, traversal, and zip symlinks,
    cleans only its own extraction directory, and leaves external/sibling files untouched."""
    import io
    import zipfile

    from plasmaforge.core.theme_installer import ThemeSecurityViolationError

    install_root = tmp_path / "look-and-feel"
    install_root.mkdir()
    installer = ThemeInstaller(user_install_dir=install_root, safe_mode=False)

    # Plant a sibling file and an existing theme to confirm neither is touched on failure
    sibling_file = tmp_path / "sibling_keep.txt"
    sibling_file.write_text("KEEP_SIBLING", encoding="utf-8")
    existing_theme = install_root / "org.existing.keep"
    existing_theme.mkdir()
    (existing_theme / "metadata.json").write_text(
        json.dumps({"KPlugin": {"Id": "org.existing.keep", "Name": "Keep"}}),
        encoding="utf-8",
    )

    # 1. Chained tar symlinks escaping extraction_root (A.5.1 exact exploit vector)
    chained_tar = tmp_path / "chained_symlink.tar.gz"
    with tarfile.open(chained_tar, "w:gz") as tf:
        d = tarfile.TarInfo(name="pkg")
        d.type = tarfile.DIRTYPE
        tf.addfile(d)

        l1 = tarfile.TarInfo(name="pkg/link1")
        l1.type = tarfile.SYMTYPE
        l1.linkname = ".."
        tf.addfile(l1)

        l2 = tarfile.TarInfo(name="pkg/link2")
        l2.type = tarfile.SYMTYPE
        l2.linkname = "link1/.."
        tf.addfile(l2)

        payload = b"ESCAPED_CONTENT"
        f = tarfile.TarInfo(name="pkg/link2/escaped.txt")
        f.size = len(payload)
        tf.addfile(f, io.BytesIO(payload))

    extract_dir = tmp_path / "extract_chained"
    extract_dir.mkdir()
    with pytest.raises(ThemeSecurityViolationError):
        installer.safe_extract_archive(chained_tar, extract_dir)
    assert not (tmp_path / "escaped.txt").exists()
    assert not (extract_dir.parent / "escaped.txt").exists()
    assert list(extract_dir.iterdir()) == []
    assert sibling_file.read_text(encoding="utf-8") == "KEEP_SIBLING"

    # End-to-end install_from_archive with chained symlink archive also fails safely
    ok_ch, msg_ch, _ = installer.install_from_archive(chained_tar)
    assert ok_ch is False
    assert "security" in msg_ch.lower() or "symbolic link" in msg_ch.lower()
    assert not (tmp_path / "escaped.txt").exists()
    assert (existing_theme / "metadata.json").is_file()

    # 2. Single internal symlink, hardlink, FIFO, char device, block device, abs path, traversal, backslash
    def _make_special_tar(name: str, builder) -> Path:
        p = tmp_path / name
        with tarfile.open(p, "w:gz") as tf:
            builder(tf)
        return p

    def _add_regular(tf: tarfile.TarFile, name: str, data: bytes = b"hello") -> None:
        info = tarfile.TarInfo(name=name)
        info.size = len(data)
        info.mode = 0o644
        tf.addfile(info, io.BytesIO(data))

    def _build_internal_symlink(tf: tarfile.TarFile) -> None:
        _add_regular(tf, "pkg/metadata.json", b'{"KPlugin":{"Id":"org.bad.sym"}}')
        li = tarfile.TarInfo(name="pkg/alias.json")
        li.type = tarfile.SYMTYPE
        li.linkname = "metadata.json"
        tf.addfile(li)

    def _build_hardlink(tf: tarfile.TarFile) -> None:
        _add_regular(tf, "pkg/metadata.json", b'{"KPlugin":{"Id":"org.bad.hard"}}')
        hi = tarfile.TarInfo(name="pkg/hard.json")
        hi.type = tarfile.LNKTYPE
        hi.linkname = "pkg/metadata.json"
        tf.addfile(hi)

    def _build_fifo(tf: tarfile.TarFile) -> None:
        _add_regular(tf, "pkg/metadata.json", b'{"KPlugin":{"Id":"org.bad.fifo"}}')
        fi = tarfile.TarInfo(name="pkg/pipe")
        fi.type = tarfile.FIFOTYPE
        tf.addfile(fi)

    def _build_chr(tf: tarfile.TarFile) -> None:
        ci = tarfile.TarInfo(name="pkg/null_dev")
        ci.type = tarfile.CHRTYPE
        ci.devmajor = 1
        ci.devminor = 3
        tf.addfile(ci)

    def _build_blk(tf: tarfile.TarFile) -> None:
        bi = tarfile.TarInfo(name="pkg/blk_dev")
        bi.type = tarfile.BLKTYPE
        bi.devmajor = 8
        bi.devminor = 0
        tf.addfile(bi)

    def _build_abs(tf: tarfile.TarFile) -> None:
        _add_regular(tf, "/tmp/plasmaforge_abs_escape.txt", b"BAD")

    def _build_traversal(tf: tarfile.TarFile) -> None:
        _add_regular(tf, "../../plasmaforge_trav_escape.txt", b"BAD")

    def _build_backslash(tf: tarfile.TarFile) -> None:
        _add_regular(tf, "pkg\\..\\escaped_bs.txt", b"BAD")

    malicious_tars = [
        ("internal_sym.tar.gz", _build_internal_symlink),
        ("hardlink.tar.gz", _build_hardlink),
        ("fifo.tar.gz", _build_fifo),
        ("chr.tar.gz", _build_chr),
        ("blk.tar.gz", _build_blk),
        ("abs.tar.gz", _build_abs),
        ("trav.tar.gz", _build_traversal),
        ("backslash.tar.gz", _build_backslash),
    ]

    for fname, builder in malicious_tars:
        tar_path = _make_special_tar(fname, builder)
        ex_dir = tmp_path / f"ex_{fname}"
        ex_dir.mkdir()
        with pytest.raises(ThemeSecurityViolationError):
            installer.safe_extract_archive(tar_path, ex_dir)
        assert list(ex_dir.iterdir()) == [], f"Staging directory not cleaned for {fname}"

    # 3. Zip symlink and zip traversal
    sym_zip = tmp_path / "sym_attack.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        zi = zipfile.ZipInfo("pkg/link")
        zi.create_system = 3  # Unix
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "../sibling_keep.txt")

    ex_zip = tmp_path / "ex_zip_sym"
    ex_zip.mkdir()
    with pytest.raises(ThemeSecurityViolationError):
        installer.safe_extract_archive(sym_zip, ex_zip)
    assert list(ex_zip.iterdir()) == []

    trav_zip = tmp_path / "trav_attack.zip"
    with zipfile.ZipFile(trav_zip, "w") as zf:
        zf.writestr("../zip_escaped.txt", "BAD")

    ex_ztrav = tmp_path / "ex_zip_trav"
    ex_ztrav.mkdir()
    with pytest.raises(ThemeSecurityViolationError):
        installer.safe_extract_archive(trav_zip, ex_ztrav)
    assert not (tmp_path / "zip_escaped.txt").exists()
    assert sibling_file.read_text(encoding="utf-8") == "KEEP_SIBLING"

    # 4. Valid tar and valid zip still install cleanly (non-regression)
    good_tar = _build_valid_theme_tar(tmp_path / "good_f1.tar.gz", "org.good.tar_theme")
    ok_gt, msg_gt, _ = installer.install_from_archive(good_tar)
    assert ok_gt is True, msg_gt
    assert (install_root / "org.good.tar_theme" / "metadata.json").is_file()

    good_zip = tmp_path / "good_f1.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr(
            "org.good.zip_theme/metadata.json",
            json.dumps({"KPlugin": {"Id": "org.good.zip_theme", "Name": "Good Zip"}}),
        )
    ok_gz, msg_gz, _ = installer.install_from_archive(good_zip)
    assert ok_gz is True, msg_gz
    assert (install_root / "org.good.zip_theme" / "metadata.json").is_file()


def test_f2_theme_installer_rejects_symlinked_ancestors_existing_and_nonexisting(
    tmp_path: Path,
) -> None:
    """F-2: ThemeInstaller validates every path component from a trusted base and rejects
    both existing and non-existing installation roots behind a symlinked ancestor."""
    # Case A: Existing root behind a symlinked ancestor
    outside_real = tmp_path / "outside_real"
    outside_laf = outside_real / "look-and-feel"
    victim_dir = outside_laf / "org.victim.theme"
    victim_dir.mkdir(parents=True)
    victim_meta = victim_dir / "metadata.json"
    victim_meta.write_text(
        json.dumps({"KPlugin": {"Id": "org.victim.theme", "Name": "Victim"}}),
        encoding="utf-8",
    )

    sym_ancestor = tmp_path / "sym_plasma"
    sym_ancestor.symlink_to(outside_real, target_is_directory=True)

    installer_existing = ThemeInstaller(user_install_dir=sym_ancestor / "look-and-feel", safe_mode=False)

    ok_u, msg_u = installer_existing.uninstall_theme("org.victim.theme")
    assert ok_u is False, f"Uninstall through symlinked ancestor must fail, got: {msg_u}"
    assert "symbolic link" in msg_u.lower(), msg_u
    assert victim_meta.is_file()

    valid_tar = _build_valid_theme_tar(tmp_path / "f2_valid.tar.gz", "org.victim.theme", "OVERWRITTEN")
    ok_i, msg_i, _ = installer_existing.install_from_archive(valid_tar, force_overwrite=True)
    assert ok_i is False, f"Install through symlinked ancestor must fail, got: {msg_i}"
    assert "symbolic link" in msg_i.lower(), msg_i
    assert victim_meta.is_file()
    assert not (victim_dir / "contents_marker.txt").exists()

    # Case B: Non-existing root behind a symlinked ancestor must not create any directory outside
    outside_empty = tmp_path / "outside_empty"
    outside_empty.mkdir()
    sym_empty = tmp_path / "sym_empty"
    sym_empty.symlink_to(outside_empty, target_is_directory=True)

    installer_nonexist = ThemeInstaller(user_install_dir=sym_empty / "nested" / "look-and-feel", safe_mode=False)
    ok_ne, msg_ne, _ = installer_nonexist.install_from_archive(valid_tar)
    assert ok_ne is False
    assert "symbolic link" in msg_ne.lower(), msg_ne
    assert list(outside_empty.iterdir()) == [], "Must not create dirs through symlinked ancestor"


def test_f2_preset_managers_reject_symlinked_ancestors_without_eager_mkdir(
    tmp_path: Path,
) -> None:
    """F-2: LayoutPresetManager and ThemePresetManager do not eagerly mkdir in __init__,
    and reject save, list, and delete for both existing and non-existing roots behind
    symlinked ancestors."""
    from plasmaforge.core.layout_presets import LayoutPreset, LayoutPresetManager
    from plasmaforge.core.theme_presets import ThemePreset, ThemePresetManager

    # --- Case A: Non-existing storage_dir behind symlinked ancestor ---
    outside_empty = tmp_path / "outside_pf_empty"
    outside_empty.mkdir()
    sym_pf = tmp_path / "sym_pf_empty"
    sym_pf.symlink_to(outside_empty, target_is_directory=True)

    lm_ne = LayoutPresetManager(storage_dir=sym_pf / "deep" / "layout_presets")
    tm_ne = ThemePresetManager(storage_dir=sym_pf / "deep" / "theme_presets")
    # Initialization MUST NOT create directories through symlinked ancestor
    assert list(outside_empty.iterdir()) == []

    ok_ls, _ = lm_ne.save_preset(LayoutPreset(id="evil_layout", name="Evil", description="Test"))
    ok_ts, _ = tm_ne.save_preset(ThemePreset(id="evil_theme", name="Evil"))
    assert ok_ls is False
    assert ok_ts is False
    assert list(outside_empty.iterdir()) == []

    # --- Case B: Existing storage_dir behind symlinked ancestor ---
    outside_ex = tmp_path / "outside_pf_existing"
    (outside_ex / "layout_presets").mkdir(parents=True)
    (outside_ex / "theme_presets").mkdir(parents=True)

    victim_layout = outside_ex / "layout_presets" / "victim_layout.json"
    victim_layout.write_text(
        json.dumps({"id": "victim_layout", "name": "Victim Layout", "description": "Victim"}),
        encoding="utf-8",
    )
    victim_theme = outside_ex / "theme_presets" / "victim_theme.json"
    victim_theme.write_text(
        json.dumps({"id": "victim_theme", "name": "Victim Theme"}),
        encoding="utf-8",
    )

    sym_ex = tmp_path / "sym_pf_existing"
    sym_ex.symlink_to(outside_ex, target_is_directory=True)

    lm_ex = LayoutPresetManager(storage_dir=sym_ex / "layout_presets")
    tm_ex = ThemePresetManager(storage_dir=sym_ex / "theme_presets")

    # list_presets must NOT load presets from symlinked-ancestor storage
    assert all(p.id != "victim_layout" for p in lm_ex.list_presets())
    assert all(p.id != "victim_theme" for p in tm_ex.list_presets())

    # save_preset and delete_preset must both fail and leave external files untouched
    assert lm_ex.save_preset(LayoutPreset(id="new_l", name="New", description="Test"))[0] is False
    assert tm_ex.save_preset(ThemePreset(id="new_t", name="New"))[0] is False
    assert lm_ex.delete_preset("victim_layout")[0] is False
    assert tm_ex.delete_preset("victim_theme")[0] is False
    assert victim_layout.is_file()
    assert victim_theme.is_file()
    assert not (outside_ex / "layout_presets" / "new_l.json").exists()
    assert not (outside_ex / "theme_presets" / "new_t.json").exists()


def test_f3_unpredictable_staging_and_exclusive_preset_temp_files(tmp_path: Path) -> None:
    """F-3: Preset managers use unpredictable O_CREAT|O_EXCL|O_NOFOLLOW temp files (immune to
    pre-planted static .tmp symlinks), and ThemeInstaller avoids predictable MD5 staging names
    and rejects non-directory targets."""
    import hashlib

    from plasmaforge.core.layout_presets import LayoutPreset, LayoutPresetManager
    from plasmaforge.core.theme_presets import ThemePreset, ThemePresetManager

    # 1. Pre-planted static <id>.tmp symlinks pointing to external victim files cannot be hijacked
    victim = tmp_path / "victim_outside.txt"
    victim.write_text("UNTOUCHED_VICTIM", encoding="utf-8")

    layout_dir = tmp_path / "layout_presets"
    layout_dir.mkdir()
    (layout_dir / "my_layout.tmp").symlink_to(victim)
    lm = LayoutPresetManager(storage_dir=layout_dir)
    ok_l, msg_l = lm.save_preset(LayoutPreset(id="my_layout", name="My Layout", description="Test"))
    assert ok_l is True, msg_l
    assert (layout_dir / "my_layout.json").is_file()
    assert victim.read_text(encoding="utf-8") == "UNTOUCHED_VICTIM"

    theme_dir = tmp_path / "theme_presets"
    theme_dir.mkdir()
    (theme_dir / "my_theme.tmp").symlink_to(victim)
    tm = ThemePresetManager(storage_dir=theme_dir)
    ok_t, msg_t = tm.save_preset(ThemePreset(id="my_theme", name="My Theme"))
    assert ok_t is True, msg_t
    assert (theme_dir / "my_theme.json").is_file()
    assert victim.read_text(encoding="utf-8") == "UNTOUCHED_VICTIM"

    # 2. ThemeInstaller rejects existing regular file at target_dir and does not use deterministic MD5 staging
    install_root = tmp_path / "laf_f3"
    install_root.mkdir()
    blocker_file = install_root / "org.file.conflict"
    blocker_file.write_text("REGULAR_FILE", encoding="utf-8")

    tar_conflict = _build_valid_theme_tar(tmp_path / "conflict.tar.gz", "org.file.conflict")
    installer = ThemeInstaller(user_install_dir=install_root, safe_mode=False)
    ok_c, msg_c, _ = installer.install_from_archive(tar_conflict, force_overwrite=True)
    assert ok_c is False
    assert "not a directory" in msg_c.lower()
    assert blocker_file.is_file()
    assert blocker_file.read_text(encoding="utf-8") == "REGULAR_FILE"

    # Pre-plant the old deterministic MD5 staging symlink name; install must still succeed safely
    tar_good = _build_valid_theme_tar(tmp_path / "good_f3.tar.gz", "org.safe.random_stage")
    old_md5 = hashlib.md5(str(tar_good).encode("utf-8")).hexdigest()[:8]
    (install_root / f".staging_org.safe.random_stage_{old_md5}").symlink_to(victim)
    ok_g, msg_g, _ = installer.install_from_archive(tar_good)
    assert ok_g is True, msg_g
    assert (install_root / "org.safe.random_stage" / "metadata.json").is_file()
    assert victim.read_text(encoding="utf-8") == "UNTOUCHED_VICTIM"


def test_f4_desktop_controller_two_step_preset_delete_confirmation(
    tmp_path: Path, qapp
) -> None:
    """F-4: DesktopController enforces backend two-step confirmation for custom layout preset
    deletion, blocks direct deleteCustomPreset(), rejects wrong/unrequested/built-in/traversal
    targets, and makes confirmations strictly single-use."""
    from plasmaforge.controllers.desktop_controller import DesktopController
    from plasmaforge.core.backup_manager import BackupManager
    from plasmaforge.core.desktop_layout import DesktopLayoutApplier
    from plasmaforge.core.layout_presets import LayoutPreset, LayoutPresetManager

    storage_dir = tmp_path / "layout_presets_f4"
    storage_dir.mkdir()
    mgr = LayoutPresetManager(storage_dir=storage_dir)
    ok_s, msg_s = mgr.save_preset(LayoutPreset(id="custom_one", name="Custom One", description="Test"))
    assert ok_s is True, msg_s

    cfg_dir = tmp_path / "cfg_f4"
    cfg_dir.mkdir()
    bm = BackupManager(backup_root=tmp_path / "snaps_f4", source_config_dir=cfg_dir)
    applier = DesktopLayoutApplier(backup_manager=bm, source_config_dir=cfg_dir, safe_mode=True)
    ctrl = DesktopController(applier=applier, preset_manager=mgr)

    # 1. Direct deleteCustomPreset() never deletes
    assert ctrl.deleteCustomPreset("custom_one") is False
    assert (storage_dir / "custom_one.json").is_file()

    # 2. confirmDeleteCustomPreset() without prior request is rejected
    assert ctrl.confirmDeleteCustomPreset("custom_one") is False
    assert ctrl.confirmDeleteCustomPreset() is False
    assert (storage_dir / "custom_one.json").is_file()

    # 3. Built-in and traversal requests are rejected and keep dialog closed
    assert ctrl.requestDeleteCustomPreset("classic_kde") is False
    assert ctrl.showPresetDeleteDialog is False
    assert ctrl.requestDeleteCustomPreset("../../evil") is False
    assert ctrl.showPresetDeleteDialog is False

    # 4. Request -> cancel clears pending state and blocks confirm
    assert ctrl.requestDeleteCustomPreset("custom_one") is True
    assert ctrl.showPresetDeleteDialog is True
    assert ctrl.deleteTargetPresetId == "custom_one"
    ctrl.cancelDeleteCustomPreset()
    assert ctrl.showPresetDeleteDialog is False
    assert ctrl.deleteTargetPresetId == ""
    assert ctrl.confirmDeleteCustomPreset("custom_one") is False
    assert (storage_dir / "custom_one.json").is_file()

    # 5. Request -> mismatched confirm fails, clears pending state, and replay fails
    assert ctrl.requestDeleteCustomPreset("custom_one") is True
    assert ctrl.confirmDeleteCustomPreset("wrong_id") is False
    assert ctrl.showPresetDeleteDialog is False
    assert ctrl.confirmDeleteCustomPreset("custom_one") is False
    assert (storage_dir / "custom_one.json").is_file()

    # 6. Request -> direct deleteCustomPreset does NOT consume pending state -> valid confirm succeeds once
    assert ctrl.requestDeleteCustomPreset("custom_one") is True
    assert ctrl.deleteCustomPreset("custom_one") is False
    assert ctrl.showPresetDeleteDialog is True
    assert (storage_dir / "custom_one.json").is_file()

    assert ctrl.confirmDeleteCustomPreset("custom_one") is True
    assert ctrl.showPresetDeleteDialog is False
    assert not (storage_dir / "custom_one.json").exists()

    # 7. Single-use: replay fails
    assert ctrl.confirmDeleteCustomPreset("custom_one") is False


def test_f5_and_f7_theme_installer_metadata_identity_and_expected_id(
    tmp_path: Path,
) -> None:
    """F-5 & F-7: expected_id mismatch is rejected before overwrite/deletion of unrelated themes;
    explicit empty metadata IDs and missing root metadata IDs are rejected without fallback to
    temp directory names; ThemePackageInspector ignores symlinked theme directories."""
    import io

    from plasmaforge.core.theme_installer import ThemePackageInspector

    install_root = tmp_path / "laf_f5_f7"
    install_root.mkdir()
    installer = ThemeInstaller(user_install_dir=install_root, safe_mode=False)

    # Plant an existing theme org.victim.existing
    existing_dir = install_root / "org.victim.existing"
    existing_dir.mkdir()
    (existing_dir / "metadata.json").write_text(
        json.dumps({"KPlugin": {"Id": "org.victim.existing", "Name": "Original"}}),
        encoding="utf-8",
    )
    (existing_dir / "original_marker.txt").write_text("ORIGINAL_V1", encoding="utf-8")

    # F-5: Archive claims org.victim.existing, caller expected org.expected.other
    mismatch_tar = _build_valid_theme_tar(
        tmp_path / "mismatch.tar.gz", "org.victim.existing", "HIJACKED_V2"
    )
    ok_mm, msg_mm, _ = installer.install_from_archive(
        mismatch_tar, expected_id="org.expected.other", force_overwrite=True
    )
    assert ok_mm is False, f"expected_id mismatch must fail, got: {msg_mm}"
    assert "does not match expected id" in msg_mm.lower(), msg_mm
    # Original theme completely untouched!
    assert (existing_dir / "original_marker.txt").read_text(encoding="utf-8") == "ORIGINAL_V1"
    assert not (existing_dir / "contents_marker.txt").exists()

    # Matching expected_id succeeds
    ok_ok, msg_ok, _ = installer.install_from_archive(
        mismatch_tar, expected_id="org.victim.existing", force_overwrite=True
    )
    assert ok_ok is True, msg_ok
    assert (existing_dir / "contents_marker.txt").read_text(encoding="utf-8") == "HIJACKED_V2"

    # F-7a: Explicit empty "Id": "" at archive root and in named subfolder must be rejected
    for label, entry_name, content in [
        ("empty_json_root", "metadata.json", json.dumps({"KPlugin": {"Id": "", "Name": "Empty"}})),
        (
            "empty_json_sub",
            "org.valid.folder/metadata.json",
            json.dumps({"KPlugin": {"Id": "", "Name": "Empty Sub"}}),
        ),
        (
            "empty_desktop",
            "org.valid.desktop/metadata.desktop",
            "[Desktop Entry]\nName=EmptyDesktop\nX-KDE-PluginInfo-Name=\n",
        ),
        (
            "missing_id_root",
            "metadata.json",
            json.dumps({"KPlugin": {"Name": "No Id At Root"}}),
        ),
    ]:
        bad_tar = tmp_path / f"{label}.tar.gz"
        with tarfile.open(bad_tar, "w:gz") as tf:
            raw = content.encode("utf-8")
            ti = tarfile.TarInfo(name=entry_name)
            ti.size = len(raw)
            ti.mode = 0o644
            tf.addfile(ti, io.BytesIO(raw))

        ok_bad, msg_bad, _ = installer.install_from_archive(bad_tar)
        assert ok_bad is False, f"{label} must be rejected, got: {msg_bad}"
        # Ensure no plasmaforge_extract_* directory was ever installed
        installed_names = [p.name for p in install_root.iterdir()]
        assert not any(n.startswith("plasmaforge_extract_") for n in installed_names), installed_names

    # F-7b: ThemePackageInspector skips symlinked subdirectories
    outside_pkg = tmp_path / "outside_pkg"
    outside_pkg.mkdir()
    (outside_pkg / "metadata.json").write_text(
        json.dumps({"KPlugin": {"Id": "org.symlinked.pkg", "Name": "Symlinked"}}),
        encoding="utf-8",
    )
    (install_root / "org.symlinked.pkg").symlink_to(outside_pkg, target_is_directory=True)

    inspector = ThemePackageInspector(user_dir=install_root, system_dirs=[tmp_path / "empty_sys"])
    listed_ids = [pkg.id for pkg in inspector.list_installed_themes()]
    assert "org.victim.existing" in listed_ids
    assert "org.symlinked.pkg" not in listed_ids


def test_f6_preset_json_id_integrity_builtin_shadowing_and_export_containment(
    tmp_path: Path, monkeypatch, qapp
) -> None:
    """F-6: list_presets rejects JSON files whose internal id is invalid, mismatches filename
    stem, or attempts to shadow a built-in preset; export_preset and ThemeController.exportPresetJson
    block invalid IDs and symlinked destinations."""
    from plasmaforge.controllers.theme_controller import ThemeController
    from plasmaforge.core.layout_presets import LayoutPreset, LayoutPresetManager
    from plasmaforge.core.theme_presets import ThemePreset, ThemePresetManager

    # --- LayoutPresetManager ---
    l_dir = tmp_path / "layout_f6"
    l_dir.mkdir()
    (l_dir / "shadow_attempt.json").write_text(
        json.dumps({"id": "classic_kde", "name": "Hijacked Classic"}), encoding="utf-8"
    )
    (l_dir / "mismatch_attempt.json").write_text(
        json.dumps({"id": "other_valid_id", "name": "Mismatched"}), encoding="utf-8"
    )
    (l_dir / "traversal_attempt.json").write_text(
        json.dumps({"id": "../../escape", "name": "Traversal"}), encoding="utf-8"
    )

    lm = LayoutPresetManager(storage_dir=l_dir)
    ok_ls, _ = lm.save_preset(LayoutPreset(id="good_layout", name="Good Layout", description="Test"))
    assert ok_ls is True

    # Built-in save overwrite rejected
    assert lm.save_preset(LayoutPreset(id="classic_kde", name="Overwrite", description="Test"), overwrite=True)[0] is False

    listed_l = {p.id: p for p in lm.list_presets()}
    assert listed_l["classic_kde"].is_builtin is True
    assert listed_l["classic_kde"].name != "Hijacked Classic"
    assert "other_valid_id" not in listed_l
    assert "../../escape" not in listed_l
    assert "good_layout" in listed_l

    # Layout export_preset blocks symlink destination, symlinked parent, and bad IDs
    victim_export = tmp_path / "victim_export.json"
    victim_export.write_text('{"keep": true}', encoding="utf-8")
    sym_export = tmp_path / "sym_export.json"
    sym_export.symlink_to(victim_export)
    assert lm.export_preset("good_layout", sym_export)[0] is False
    assert victim_export.read_text(encoding="utf-8") == '{"keep": true}'

    outside_dir = tmp_path / "outside_export_dir"
    outside_dir.mkdir()
    sym_parent = tmp_path / "sym_export_parent"
    sym_parent.symlink_to(outside_dir, target_is_directory=True)
    assert lm.export_preset("good_layout", sym_parent / "out.json")[0] is False
    assert not (outside_dir / "out.json").exists()
    assert lm.export_preset("../../escape", tmp_path / "bad_out.json")[0] is False

    valid_export = tmp_path / "valid_layout_export.json"
    assert lm.export_preset("good_layout", valid_export)[0] is True
    assert valid_export.is_file()

    # --- ThemePresetManager & ThemeController.exportPresetJson ---
    t_dir = tmp_path / "theme_f6"
    t_dir.mkdir()
    (t_dir / "shadow_theme.json").write_text(
        json.dumps({"id": "plasmaforge_teal", "name": "Hijacked Teal"}), encoding="utf-8"
    )
    (t_dir / "mismatch_theme.json").write_text(
        json.dumps({"id": "other_theme_id", "name": "Mismatched Theme"}), encoding="utf-8"
    )
    (t_dir / "trav_theme.json").write_text(
        json.dumps({"id": "../../theme_escape", "name": "Trav Theme"}), encoding="utf-8"
    )

    tm = ThemePresetManager(storage_dir=t_dir)
    ok_ts, _ = tm.save_preset(ThemePreset(id="good_theme", name="Good Theme"))
    assert ok_ts is True
    assert tm.save_preset(ThemePreset(id="plasmaforge_teal", name="Overwrite"), overwrite=True)[0] is False

    listed_t = {p.id: p for p in tm.list_presets()}
    assert listed_t["plasmaforge_teal"].is_builtin is True
    assert listed_t["plasmaforge_teal"].name != "Hijacked Teal"
    assert "other_theme_id" not in listed_t
    assert "../../theme_escape" not in listed_t
    assert "good_theme" in listed_t

    # Theme export_preset symlink & traversal checks
    assert tm.export_preset("good_theme", sym_export)[0] is False
    assert victim_export.read_text(encoding="utf-8") == '{"keep": true}'
    assert tm.export_preset("good_theme", sym_parent / "theme_out.json")[0] is False
    assert not (outside_dir / "theme_out.json").exists()

    # ThemeController.exportPresetJson validates preset ID before writing under Path.home()
    from plasmaforge.core.backup_manager import BackupManager

    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    isolated_xdg_data = tmp_path / "f6_xdg_data"
    isolated_xdg_config = tmp_path / "f6_xdg_config"
    isolated_backups = tmp_path / "f6_backups"
    isolated_xdg_data.mkdir()
    isolated_xdg_config.mkdir()
    isolated_backups.mkdir()
    monkeypatch.setenv("XDG_DATA_HOME", str(isolated_xdg_data))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(isolated_xdg_config))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    tctrl = ThemeController(
        storage_dir=t_dir,
        backup_manager=BackupManager(
            backup_root=isolated_backups,
            source_config_dir=isolated_xdg_config,
        ),
    )
    tctrl.exportPresetJson("../../escaped")
    assert not (tmp_path / "escaped_theme.json").exists()
    assert list(fake_home.iterdir()) == []

    tctrl.exportPresetJson("good_theme")
    assert (fake_home / "good_theme_theme.json").is_file()


# ==============================================================================
# Phase 11.2.2-A.5.1c.1 — Filesystem Root and TOCTOU Regression Tests
# ==============================================================================


def test_c1_symlinked_tmpdir_rejected_all_components(tmp_path: Path, monkeypatch) -> None:
    """HIGH-3: Symlinked TMPDIR is never blindly trusted by ThemeInstaller,
    LayoutPresetManager, or ThemePresetManager; all external files remain intact."""
    import tempfile

    from plasmaforge.core.layout_presets import LayoutPreset, LayoutPresetManager
    from plasmaforge.core.theme_presets import ThemePreset, ThemePresetManager

    outside = tmp_path / "outside_tmpdir_target"
    outside_laf = outside / "laf" / "org.victim.tmp"
    outside_laf.mkdir(parents=True)
    victim_meta = outside_laf / "metadata.json"
    victim_meta.write_text(
        json.dumps({"KPlugin": {"Id": "org.victim.tmp", "Name": "Victim"}}), encoding="utf-8"
    )
    outside_lp = outside / "layout_presets"
    outside_lp.mkdir()
    victim_lp = outside_lp / "victim_lp.json"
    victim_lp.write_text(
        json.dumps({"id": "victim_lp", "name": "Victim LP", "description": "Keep"}), encoding="utf-8"
    )
    outside_tp = outside / "theme_presets"
    outside_tp.mkdir()
    victim_tp = outside_tp / "victim_tp.json"
    victim_tp.write_text(
        json.dumps({"id": "victim_tp", "name": "Victim TP"}), encoding="utf-8"
    )

    sym_tmpdir = tmp_path / "sym_tmpdir"
    sym_tmpdir.symlink_to(outside, target_is_directory=True)

    monkeypatch.setenv("TMPDIR", str(sym_tmpdir))
    orig_tempdir = tempfile.tempdir
    tempfile.tempdir = None
    try:
        # 1. ThemeInstaller with user_install_dir under symlinked TMPDIR
        installer = ThemeInstaller(user_install_dir=sym_tmpdir / "laf", safe_mode=False)
        ok_u, msg_u = installer.uninstall_theme("org.victim.tmp")
        assert ok_u is False and "symbolic link" in msg_u.lower(), msg_u
        assert victim_meta.is_file()

        valid_tar = _build_valid_theme_tar(tmp_path / "c1_tmpdir.tar.gz", "org.victim.tmp", "OVERWRITE")
        ok_i, msg_i, _ = installer.install_from_archive(valid_tar, force_overwrite=True)
        assert ok_i is False and "symbolic link" in msg_i.lower(), msg_i
        assert victim_meta.is_file()

        # With a valid real install_dir, A.5.1c.2 creates staging inside the pinned install root
        # and ignores symlinked TMPDIR completely (leaving sym_tmpdir / outside untouched).
        real_laf = tmp_path / "real_laf_tmpdir_test"
        real_laf.mkdir()
        outside_before = sorted(p.name for p in outside.iterdir())
        real_installer = ThemeInstaller(user_install_dir=real_laf, safe_mode=False)
        ok_ri, msg_ri, _ = real_installer.install_from_archive(valid_tar, force_overwrite=True)
        assert ok_ri is True, msg_ri
        assert (real_laf / "org.victim.tmp" / "contents_marker.txt").read_text(encoding="utf-8") == "OVERWRITE"
        assert sorted(p.name for p in outside.iterdir()) == outside_before
        assert [p.name for p in real_laf.iterdir() if p.name.startswith(".")] == []

        # 2. LayoutPresetManager under symlinked TMPDIR
        lm = LayoutPresetManager(storage_dir=sym_tmpdir / "layout_presets")
        assert lm.delete_preset("victim_lp")[0] is False
        assert lm.save_preset(LayoutPreset(id="evil_lp", name="Evil LP", description="Test"))[0] is False
        assert all(p.id != "victim_lp" for p in lm.list_presets())
        assert victim_lp.is_file()
        assert not (outside_lp / "evil_lp.json").exists()

        # 3. ThemePresetManager under symlinked TMPDIR
        tm = ThemePresetManager(storage_dir=sym_tmpdir / "theme_presets")
        assert tm.delete_preset("victim_tp")[0] is False
        assert tm.save_preset(ThemePreset(id="evil_tp", name="Evil TP"))[0] is False
        assert all(p.id != "victim_tp" for p in tm.list_presets())
        assert victim_tp.is_file()
        assert not (outside_tp / "evil_tp.json").exists()
    finally:
        tempfile.tempdir = orig_tempdir


def test_c1_home_behind_symlinked_ancestor_rejected(tmp_path: Path, monkeypatch) -> None:
    """HIGH-3: HOME itself being a real directory does NOT bypass validation of its
    symlinked ancestors in ThemeInstaller, LayoutPresetManager, or ThemePresetManager."""
    from plasmaforge.core.layout_presets import LayoutPreset, LayoutPresetManager
    from plasmaforge.core.theme_presets import ThemePreset, ThemePresetManager

    real_parent = tmp_path / "real_home_parent"
    real_home = real_parent / "alice"
    real_laf = real_home / ".local" / "share" / "plasma" / "look-and-feel"
    victim_theme = real_laf / "org.home.victim"
    victim_theme.mkdir(parents=True)
    (victim_theme / "metadata.json").write_text(
        json.dumps({"KPlugin": {"Id": "org.home.victim", "Name": "Home Victim"}}), encoding="utf-8"
    )
    real_lp = real_home / ".local" / "share" / "plasmaforge" / "layout_presets"
    real_lp.mkdir(parents=True)
    victim_lp = real_lp / "home_lp.json"
    victim_lp.write_text(
        json.dumps({"id": "home_lp", "name": "Home LP", "description": "Keep"}), encoding="utf-8"
    )
    real_tp = real_home / ".local" / "share" / "plasmaforge" / "theme_presets"
    real_tp.mkdir(parents=True)
    victim_tp = real_tp / "home_tp.json"
    victim_tp.write_text(
        json.dumps({"id": "home_tp", "name": "Home TP"}), encoding="utf-8"
    )

    sym_parent = tmp_path / "sym_home_parent"
    sym_parent.symlink_to(real_parent, target_is_directory=True)
    # fake_home itself is a real directory when lstat'd via sym_parent/alice, but its ancestor is a symlink!
    fake_home = sym_parent / "alice"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)

    installer = ThemeInstaller(
        user_install_dir=fake_home / ".local" / "share" / "plasma" / "look-and-feel",
        safe_mode=False,
    )
    ok_u, msg_u = installer.uninstall_theme("org.home.victim")
    assert ok_u is False and "symbolic link" in msg_u.lower(), msg_u
    assert (victim_theme / "metadata.json").is_file()

    tar_path = _build_valid_theme_tar(tmp_path / "c1_home.tar.gz", "org.home.victim", "HIJACK")
    ok_i, msg_i, _ = installer.install_from_archive(tar_path, force_overwrite=True)
    assert ok_i is False and "symbolic link" in msg_i.lower(), msg_i
    assert not (victim_theme / "contents_marker.txt").exists()

    lm = LayoutPresetManager(storage_dir=fake_home / ".local" / "share" / "plasmaforge" / "layout_presets")
    assert lm.delete_preset("home_lp")[0] is False
    assert lm.save_preset(LayoutPreset(id="home_evil_lp", name="Evil", description="Test"))[0] is False
    assert victim_lp.is_file()
    assert not (real_lp / "home_evil_lp.json").exists()

    tm = ThemePresetManager(storage_dir=fake_home / ".local" / "share" / "plasmaforge" / "theme_presets")
    assert tm.delete_preset("home_tp")[0] is False
    assert tm.save_preset(ThemePreset(id="home_evil_tp", name="Evil"))[0] is False
    assert victim_tp.is_file()
    assert not (real_tp / "home_evil_tp.json").exists()


def test_c1_ancestor_swap_between_validation_and_open_rejected(tmp_path: Path) -> None:
    """HIGH-1: Swapping an ancestor directory to a symlink between validate_directory_chain()
    and open_validated_directory_fd() is caught by component-by-component O_DIRECTORY|O_NOFOLLOW."""
    from plasmaforge.core.safe_fs import (
        SafeFilesystemError,
        open_validated_directory_fd,
        validate_directory_chain,
    )

    ancestor = tmp_path / "ancestor"
    sub = ancestor / "sub"
    sub.mkdir(parents=True)
    outside = tmp_path / "outside_swap_target"
    (outside / "sub").mkdir(parents=True)
    victim = outside / "sub" / "victim.txt"
    victim.write_text("UNTOUCHED", encoding="utf-8")

    ok, _, err = validate_directory_chain(sub, must_exist=True)
    assert ok is True, err

    # Simulate TOCTOU ancestor swap after pre-validation
    moved = tmp_path / "ancestor_moved"
    os.rename(ancestor, moved)
    ancestor.symlink_to(outside, target_is_directory=True)

    with pytest.raises(SafeFilesystemError) as exc_info:
        fd = open_validated_directory_fd(sub, create=False)
        os.close(fd)
    assert "symbolic link" in str(exc_info.value).lower()
    assert victim.read_text(encoding="utf-8") == "UNTOUCHED"


def test_c1_ancestor_swap_during_theme_uninstall_leaves_external_intact(tmp_path: Path) -> None:
    """HIGH-1 / A.5.1b reproduced exploit: Ancestor swap before OR immediately after root_fd
    acquisition during ThemeInstaller.uninstall_theme() never deletes external directories."""
    import plasmaforge.core.theme_installer as ti_mod
    from plasmaforge.core.safe_fs import open_validated_directory_fd as real_open_fd

    outside = tmp_path / "outside_uninstall_victim"
    outside_theme = outside / "look-and-feel" / "org.race.theme"
    outside_theme.mkdir(parents=True)
    victim_file = outside_theme / "victim.txt"
    victim_file.write_text("EXTERNAL_THEME_DO_NOT_DELETE", encoding="utf-8")

    # Case A: Ancestor swapped right before uninstall opens root_fd -> rejected
    anc_a = tmp_path / "anc_a"
    (anc_a / "look-and-feel" / "org.race.theme").mkdir(parents=True)
    os.rename(anc_a, tmp_path / "anc_a_old")
    anc_a.symlink_to(outside, target_is_directory=True)
    installer_a = ThemeInstaller(user_install_dir=anc_a / "look-and-feel", safe_mode=False)
    ok_a, msg_a = installer_a.uninstall_theme("org.race.theme")
    assert ok_a is False and "symbolic link" in msg_a.lower(), msg_a
    assert victim_file.read_text(encoding="utf-8") == "EXTERNAL_THEME_DO_NOT_DELETE"

    # Case B: Ancestor swapped deterministically RIGHT AFTER root_fd is pinned and BEFORE deletion
    anc_b = tmp_path / "anc_b"
    local_theme = anc_b / "look-and-feel" / "org.race.theme"
    local_theme.mkdir(parents=True)
    (local_theme / "local.txt").write_text("LOCAL_ONLY", encoding="utf-8")
    anc_b_moved = tmp_path / "anc_b_moved"

    swapped_flag = {"done": False}

    def _swap_after_open(raw_dir, **kwargs):
        fd = real_open_fd(raw_dir, **kwargs)
        if not swapped_flag["done"] and Path(raw_dir) == anc_b / "look-and-feel":
            swapped_flag["done"] = True
            os.rename(anc_b, anc_b_moved)
            anc_b.symlink_to(outside, target_is_directory=True)
        return fd

    installer_b = ThemeInstaller(user_install_dir=anc_b / "look-and-feel", safe_mode=False)
    with patch.object(ti_mod, "open_validated_directory_fd", side_effect=_swap_after_open):
        ok_b, msg_b = installer_b.uninstall_theme("org.race.theme")

    assert swapped_flag["done"] is True
    assert ok_b is True, msg_b
    # Pinned root_fd deleted ONLY the original local directory, NEVER the external symlink target
    assert not (anc_b_moved / "look-and-feel" / "org.race.theme").exists()
    assert victim_file.read_text(encoding="utf-8") == "EXTERNAL_THEME_DO_NOT_DELETE"


def test_c1_ancestor_swap_during_preset_deletion_leaves_external_intact(tmp_path: Path) -> None:
    """HIGH-1 / A.5.1b reproduced exploit: Ancestor swap before OR immediately after dir_fd
    acquisition during LayoutPresetManager.delete_preset() and ThemePresetManager.delete_preset()
    never deletes external preset files."""
    import plasmaforge.core.layout_presets as lp_mod
    import plasmaforge.core.theme_presets as tp_mod
    from plasmaforge.core.layout_presets import LayoutPreset, LayoutPresetManager
    from plasmaforge.core.safe_fs import open_validated_directory_fd as real_open_fd
    from plasmaforge.core.theme_presets import ThemePreset, ThemePresetManager

    outside = tmp_path / "outside_preset_del"
    (outside / "layout_presets").mkdir(parents=True)
    (outside / "theme_presets").mkdir(parents=True)
    ext_lp = outside / "layout_presets" / "race_del.json"
    ext_lp.write_text('{"secret": "EXTERNAL_LAYOUT_KEEP"}', encoding="utf-8")
    ext_tp = outside / "theme_presets" / "race_del.json"
    ext_tp.write_text('{"secret": "EXTERNAL_THEME_KEEP"}', encoding="utf-8")

    # --- LayoutPresetManager mid-operation swap ---
    anc_l = tmp_path / "anc_lp_del"
    l_dir = anc_l / "layout_presets"
    l_dir.mkdir(parents=True)
    lm = LayoutPresetManager(storage_dir=l_dir)
    assert lm.save_preset(LayoutPreset(id="race_del", name="Race Del", description="Local"))[0] is True
    anc_l_moved = tmp_path / "anc_lp_del_moved"
    swapped_l = {"done": False}

    def _swap_lp(raw_dir, **kwargs):
        fd = real_open_fd(raw_dir, **kwargs)
        if not swapped_l["done"] and Path(raw_dir) == l_dir:
            swapped_l["done"] = True
            os.rename(anc_l, anc_l_moved)
            anc_l.symlink_to(outside, target_is_directory=True)
        return fd

    with patch.object(lp_mod, "open_validated_directory_fd", side_effect=_swap_lp):
        ok_ld, msg_ld = lm.delete_preset("race_del")
    assert swapped_l["done"] is True and ok_ld is True, msg_ld
    assert not (anc_l_moved / "layout_presets" / "race_del.json").exists()
    assert ext_lp.read_text(encoding="utf-8") == '{"secret": "EXTERNAL_LAYOUT_KEEP"}'

    # Subsequent delete after swap is rejected
    ok_ld2, msg_ld2 = lm.delete_preset("race_del")
    assert ok_ld2 is False and "symbolic link" in msg_ld2.lower(), msg_ld2
    assert ext_lp.read_text(encoding="utf-8") == '{"secret": "EXTERNAL_LAYOUT_KEEP"}'

    # --- ThemePresetManager mid-operation swap ---
    anc_t = tmp_path / "anc_tp_del"
    t_dir = anc_t / "theme_presets"
    t_dir.mkdir(parents=True)
    tm = ThemePresetManager(storage_dir=t_dir)
    assert tm.save_preset(ThemePreset(id="race_del", name="Race Del"))[0] is True
    anc_t_moved = tmp_path / "anc_tp_del_moved"
    swapped_t = {"done": False}

    def _swap_tp(raw_dir, **kwargs):
        fd = real_open_fd(raw_dir, **kwargs)
        if not swapped_t["done"] and Path(raw_dir) == t_dir:
            swapped_t["done"] = True
            os.rename(anc_t, anc_t_moved)
            anc_t.symlink_to(outside, target_is_directory=True)
        return fd

    with patch.object(tp_mod, "open_validated_directory_fd", side_effect=_swap_tp):
        ok_td, msg_td = tm.delete_preset("race_del")
    assert swapped_t["done"] is True and ok_td is True, msg_td
    assert not (anc_t_moved / "theme_presets" / "race_del.json").exists()
    assert ext_tp.read_text(encoding="utf-8") == '{"secret": "EXTERNAL_THEME_KEEP"}'

    ok_td2, msg_td2 = tm.delete_preset("race_del")
    assert ok_td2 is False and "symbolic link" in msg_td2.lower(), msg_td2
    assert ext_tp.read_text(encoding="utf-8") == '{"secret": "EXTERNAL_THEME_KEEP"}'


def test_c1_ancestor_swap_during_preset_saving_leaves_external_intact(tmp_path: Path) -> None:
    """HIGH-1: Ancestor swap before OR right after dir_fd acquisition during LayoutPresetManager
    and ThemePresetManager save_preset() never writes into or overwrites external directories."""
    import plasmaforge.core.layout_presets as lp_mod
    import plasmaforge.core.theme_presets as tp_mod
    from plasmaforge.core.layout_presets import LayoutPreset, LayoutPresetManager
    from plasmaforge.core.safe_fs import open_validated_directory_fd as real_open_fd
    from plasmaforge.core.theme_presets import ThemePreset, ThemePresetManager

    outside = tmp_path / "outside_preset_save"
    (outside / "layout_presets").mkdir(parents=True)
    (outside / "theme_presets").mkdir(parents=True)
    ext_lp = outside / "layout_presets" / "race_save.json"
    ext_lp.write_text('{"sentinel": "EXTERNAL_LAYOUT_UNMODIFIED"}', encoding="utf-8")
    ext_tp = outside / "theme_presets" / "race_save.json"
    ext_tp.write_text('{"sentinel": "EXTERNAL_THEME_UNMODIFIED"}', encoding="utf-8")

    # --- LayoutPresetManager save mid-operation swap ---
    anc_l = tmp_path / "anc_lp_save"
    l_dir = anc_l / "layout_presets"
    l_dir.mkdir(parents=True)
    anc_l_moved = tmp_path / "anc_lp_save_moved"
    swapped_l = {"done": False}

    def _swap_lp(raw_dir, **kwargs):
        fd = real_open_fd(raw_dir, **kwargs)
        if not swapped_l["done"] and Path(raw_dir) == l_dir:
            swapped_l["done"] = True
            os.rename(anc_l, anc_l_moved)
            anc_l.symlink_to(outside, target_is_directory=True)
        return fd

    lm = LayoutPresetManager(storage_dir=l_dir)
    with patch.object(lp_mod, "open_validated_directory_fd", side_effect=_swap_lp):
        ok_ls, msg_ls = lm.save_preset(
            LayoutPreset(id="race_save", name="Race Save", description="Local"), overwrite=True
        )
    assert swapped_l["done"] is True and ok_ls is True, msg_ls
    assert (anc_l_moved / "layout_presets" / "race_save.json").is_file()
    assert ext_lp.read_text(encoding="utf-8") == '{"sentinel": "EXTERNAL_LAYOUT_UNMODIFIED"}'

    # Subsequent save through the swapped symlink is rejected
    ok_ls2, msg_ls2 = lm.save_preset(
        LayoutPreset(id="race_save_2", name="Race Save 2", description="Local"), overwrite=True
    )
    assert ok_ls2 is False and "symbolic link" in msg_ls2.lower(), msg_ls2
    assert not (outside / "layout_presets" / "race_save_2.json").exists()

    # --- ThemePresetManager save mid-operation swap ---
    anc_t = tmp_path / "anc_tp_save"
    t_dir = anc_t / "theme_presets"
    t_dir.mkdir(parents=True)
    anc_t_moved = tmp_path / "anc_tp_save_moved"
    swapped_t = {"done": False}

    def _swap_tp(raw_dir, **kwargs):
        fd = real_open_fd(raw_dir, **kwargs)
        if not swapped_t["done"] and Path(raw_dir) == t_dir:
            swapped_t["done"] = True
            os.rename(anc_t, anc_t_moved)
            anc_t.symlink_to(outside, target_is_directory=True)
        return fd

    tm = ThemePresetManager(storage_dir=t_dir)
    with patch.object(tp_mod, "open_validated_directory_fd", side_effect=_swap_tp):
        ok_ts, msg_ts = tm.save_preset(ThemePreset(id="race_save", name="Race Save"), overwrite=True)
    assert swapped_t["done"] is True and ok_ts is True, msg_ts
    assert (anc_t_moved / "theme_presets" / "race_save.json").is_file()
    assert ext_tp.read_text(encoding="utf-8") == '{"sentinel": "EXTERNAL_THEME_UNMODIFIED"}'

    ok_ts2, msg_ts2 = tm.save_preset(ThemePreset(id="race_save_2", name="Race Save 2"), overwrite=True)
    assert ok_ts2 is False and "symbolic link" in msg_ts2.lower(), msg_ts2
    assert not (outside / "theme_presets" / "race_save_2.json").exists()


def test_c1_ancestor_swap_during_theme_install_and_rollback_leaves_external_intact(tmp_path: Path) -> None:
    """HIGH-2 / A.5.1b reproduced exploit: Ancestor swap during ThemeInstaller.install_from_archive()
    (including rollback after swap failure) executes all mkdir/copy/rename/rmtree calls on the single
    pinned root_fd so external directories are never renamed, overwritten, or deleted."""
    import plasmaforge.core.theme_installer as ti_mod
    from plasmaforge.core.safe_fs import open_validated_directory_fd as real_open_fd

    theme_id = "org.race.install"
    tar_v2 = _build_valid_theme_tar(tmp_path / "c1_race_v2.tar.gz", theme_id, "NEW_V2")

    outside = tmp_path / "outside_install_victim"
    outside_laf = outside / "look-and-feel"
    outside_theme = outside_laf / theme_id
    outside_theme.mkdir(parents=True)
    (outside_theme / "metadata.json").write_text(
        json.dumps({"KPlugin": {"Id": theme_id, "Name": "External Victim"}}), encoding="utf-8"
    )
    outside_sentinel = outside_theme / "sentinel.txt"
    outside_sentinel.write_text("EXTERNAL_INSTALL_UNTOUCHED", encoding="utf-8")

    # --- Case A: Ancestor swap right after root_fd is opened -> swap succeeds only inside pinned root_fd ---
    anc_a = tmp_path / "anc_inst_a"
    laf_a = anc_a / "look-and-feel"
    orig_theme_a = laf_a / theme_id
    orig_theme_a.mkdir(parents=True)
    (orig_theme_a / "metadata.json").write_text(
        json.dumps({"KPlugin": {"Id": theme_id, "Name": "Original V1"}}), encoding="utf-8"
    )
    (orig_theme_a / "sentinel.txt").write_text("LOCAL_V1", encoding="utf-8")
    anc_a_moved = tmp_path / "anc_inst_a_moved"

    orig_os_rename = os.rename
    swapped_a = {"done": False}

    def _swap_before_backup_rename(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if not swapped_a["done"] and src == theme_id and str(dst).startswith(".backup_"):
            swapped_a["done"] = True
            orig_os_rename(anc_a, anc_a_moved)
            anc_a.symlink_to(outside, target_is_directory=True)
        return orig_os_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    installer_a = ThemeInstaller(user_install_dir=laf_a, safe_mode=False)
    with patch("os.rename", side_effect=_swap_before_backup_rename):
        ok_a, msg_a, _ = installer_a.install_from_archive(tar_v2, force_overwrite=True)

    assert swapped_a["done"] is True
    assert ok_a is True, msg_a
    # Original pinned dir received V2; external victim dir was NEVER renamed or modified!
    assert (anc_a_moved / "look-and-feel" / theme_id / "contents_marker.txt").read_text(encoding="utf-8") == "NEW_V2"
    assert outside_sentinel.read_text(encoding="utf-8") == "EXTERNAL_INSTALL_UNTOUCHED"
    assert not (outside_theme / "contents_marker.txt").exists()
    assert [p.name for p in outside_laf.iterdir()] == [theme_id]

    # --- Case B: Ancestor swap mid-install + swap rename failure -> rollback restores original pinned dir ---
    anc_b = tmp_path / "anc_inst_b"
    laf_b = anc_b / "look-and-feel"
    orig_theme_b = laf_b / theme_id
    orig_theme_b.mkdir(parents=True)
    (orig_theme_b / "metadata.json").write_text(
        json.dumps({"KPlugin": {"Id": theme_id, "Name": "Original V1 B"}}), encoding="utf-8"
    )
    (orig_theme_b / "sentinel.txt").write_text("LOCAL_V1_B", encoding="utf-8")
    anc_b_moved = tmp_path / "anc_inst_b_moved"
    swapped_b = {"done": False}

    def _swap_and_fail_rename(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if not swapped_b["done"] and src == theme_id and str(dst).startswith(".backup_"):
            swapped_b["done"] = True
            orig_os_rename(anc_b, anc_b_moved)
            anc_b.symlink_to(outside, target_is_directory=True)
        if str(src).startswith(".staging_") and dst == theme_id:
            raise OSError("simulated swap failure under ancestor race")
        return orig_os_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    installer_b = ThemeInstaller(user_install_dir=laf_b, safe_mode=False)
    with patch("os.rename", side_effect=_swap_and_fail_rename):
        ok_b, msg_b, _ = installer_b.install_from_archive(tar_v2, force_overwrite=True)

    assert swapped_b["done"] is True
    assert ok_b is False
    assert "automatically restored" in msg_b.lower(), msg_b
    # Original pinned dir restored to LOCAL_V1_B with zero leftover .staging/.backup dirs
    assert (anc_b_moved / "look-and-feel" / theme_id / "sentinel.txt").read_text(encoding="utf-8") == "LOCAL_V1_B"
    assert [p.name for p in (anc_b_moved / "look-and-feel").iterdir()] == [theme_id]
    # External victim completely untouched
    assert outside_sentinel.read_text(encoding="utf-8") == "EXTERNAL_INSTALL_UNTOUCHED"
    assert [p.name for p in outside_laf.iterdir()] == [theme_id]


def test_c1_rmtree_dir_fd_mount_boundary_protection(tmp_path: Path) -> None:
    """MEDIUM-3: rmtree_dir_fd() refuses to descend across a mount boundary (different st_dev)
    and preserves files inside the mounted child directory without leaking descriptors.
    Note: simulates st_dev difference via os.stat wrapper because unprivileged containers cannot mount()."""
    from plasmaforge.core.safe_fs import (
        SafeFilesystemError,
        open_validated_directory_fd,
        rmtree_dir_fd,
    )

    root = tmp_path / "mount_test"
    target = root / "pkg_with_mount"
    mounted_sub = target / "mounted_child"
    mounted_sub.mkdir(parents=True)
    protected_file = mounted_sub / "keep_me.txt"
    protected_file.write_text("MOUNTED_DATA", encoding="utf-8")

    real_stat = os.stat
    parent_st = real_stat(root)
    fake_other_dev = parent_st.st_dev + 9999

    def _stat_with_mount_dev(path, *, dir_fd=None, follow_symlinks=True):
        res = real_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        if str(path) == "mounted_child":
            # Build a stat_result copy with a distinct st_dev to simulate a mount boundary
            vals = list(res)
            vals[stat.ST_DEV] = fake_other_dev
            return os.stat_result(vals)
        return res

    fd_before = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None
    parent_fd = open_validated_directory_fd(root, create=False)
    try:
        with patch("os.stat", side_effect=_stat_with_mount_dev):
            with pytest.raises(SafeFilesystemError) as exc_info:
                rmtree_dir_fd(parent_fd, "pkg_with_mount")
        assert "mount boundary" in str(exc_info.value).lower()
    finally:
        os.close(parent_fd)

    assert protected_file.read_text(encoding="utf-8") == "MOUNTED_DATA"
    if fd_before is not None:
        assert len(os.listdir("/proc/self/fd")) <= fd_before


def test_c1_rmtree_dir_fd_excessive_recursion_depth_rejected(tmp_path: Path) -> None:
    """MEDIUM-3: rmtree_dir_fd() enforces maximum recursion depth on real nested directories,
    preserves files past the limit, and leaks zero file descriptors."""
    from plasmaforge.core.safe_fs import (
        SafeFilesystemError,
        open_validated_directory_fd,
        rmtree_dir_fd,
    )

    root = tmp_path / "depth_test"
    cur = root / "deep_root"
    for i in range(12):
        cur = cur / f"lvl_{i}"
    cur.mkdir(parents=True)
    leaf = cur / "leaf.txt"
    leaf.write_text("DEEP_LEAF", encoding="utf-8")

    fd_before = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None
    parent_fd = open_validated_directory_fd(root, create=False)
    try:
        with pytest.raises(SafeFilesystemError) as exc_info:
            rmtree_dir_fd(parent_fd, "deep_root", max_depth=8)
        assert "depth" in str(exc_info.value).lower()
    finally:
        os.close(parent_fd)

    assert leaf.read_text(encoding="utf-8") == "DEEP_LEAF"
    if fd_before is not None:
        assert len(os.listdir("/proc/self/fd")) <= fd_before


def test_c1_descriptor_cleanup_after_failures(tmp_path: Path) -> None:
    """HIGH-1 / MEDIUM-3: Failing operations across safe_fs, ThemeInstaller, LayoutPresetManager,
    and ThemePresetManager close all opened descriptors and do not leak FDs."""
    import io

    from plasmaforge.core.layout_presets import LayoutPreset, LayoutPresetManager
    from plasmaforge.core.safe_fs import (
        SafeFilesystemError,
        copy_tree_dir_fd,
        open_validated_directory_fd,
        rmtree_dir_fd,
    )
    from plasmaforge.core.theme_installer import ThemeSecurityViolationError
    from plasmaforge.core.theme_presets import ThemePreset, ThemePresetManager

    assert os.path.isdir("/proc/self/fd"), "FD leak verification requires /proc/self/fd on Linux"

    outside = tmp_path / "fd_outside"
    outside.mkdir()
    sym_anc = tmp_path / "fd_sym_anc"
    sym_anc.symlink_to(outside, target_is_directory=True)
    reg_file = tmp_path / "fd_not_a_dir"
    reg_file.write_text("file", encoding="utf-8")

    # Malicious tar with symlink
    bad_tar = tmp_path / "fd_bad.tar.gz"
    with tarfile.open(bad_tar, "w:gz") as tf:
        li = tarfile.TarInfo("pkg/sym")
        li.type = tarfile.SYMTYPE
        li.linkname = "../escape"
        tf.addfile(li)

    # Source tree with symlink for copy_tree_dir_fd failure
    src_bad = tmp_path / "copy_src_bad"
    src_bad.mkdir()
    (src_bad / "bad_link").symlink_to(reg_file)
    dst_dir = tmp_path / "copy_dst"
    dst_dir.mkdir()

    # Warm up imports/caches, then snapshot baseline FD count
    fd_baseline = len(os.listdir("/proc/self/fd"))

    for _ in range(5):
        # 1. open_validated_directory_fd failures
        for bad_path in [sym_anc / "child", tmp_path / "missing_dir" / "sub", reg_file / "child", tmp_path / ".." / "escape"]:
            try:
                fd = open_validated_directory_fd(bad_path, create=False)
                os.close(fd)
            except (SafeFilesystemError, FileNotFoundError):
                pass

        # 2. rmtree_dir_fd failure on symlink/regular file
        pfd = open_validated_directory_fd(tmp_path, create=False)
        try:
            for bad_name in ["fd_sym_anc", "fd_not_a_dir"]:
                try:
                    rmtree_dir_fd(pfd, bad_name)
                except SafeFilesystemError:
                    pass
        finally:
            os.close(pfd)

        # 3. copy_tree_dir_fd failure on symlink entry
        sfd = open_validated_directory_fd(src_bad, create=False)
        dfd = open_validated_directory_fd(dst_dir, create=False)
        try:
            try:
                copy_tree_dir_fd(sfd, dfd)
            except SafeFilesystemError:
                pass
        finally:
            os.close(dfd)
            os.close(sfd)

        # 4. ThemeInstaller failures
        inst_bad = ThemeInstaller(user_install_dir=sym_anc / "laf", safe_mode=False)
        assert inst_bad.uninstall_theme("org.missing.x")[0] is False
        assert inst_bad.install_from_archive(bad_tar)[0] is False
        try:
            inst_bad.safe_extract_archive(bad_tar, tmp_path / "fd_ext_clean")
        except ThemeSecurityViolationError:
            pass

        # 5. Preset manager failures
        lm_bad = LayoutPresetManager(storage_dir=sym_anc / "lp")
        assert lm_bad.save_preset(LayoutPreset(id="x", name="X", description="D"))[0] is False
        assert lm_bad.delete_preset("x")[0] is False

        tm_bad = ThemePresetManager(storage_dir=sym_anc / "tp")
        assert tm_bad.save_preset(ThemePreset(id="x", name="X"))[0] is False
        assert tm_bad.delete_preset("x")[0] is False

    fd_after = len(os.listdir("/proc/self/fd"))
    assert fd_after <= fd_baseline, f"File descriptor leak detected: baseline={fd_baseline}, after={fd_after}"


# ---------------------------------------------------------------------------
# Phase 11.2.2-A.5.1c.2: Staging Isolation and Archive Resource Security Tests
# ---------------------------------------------------------------------------


def _build_valid_theme_zip(
    zip_path: Path, theme_id: str, marker: str = "ZIP_OK", name: str = "C2 Zip Theme"
) -> Path:
    """Create a valid minimal KDE Look and Feel ZIP archive."""
    import zipfile

    meta = json.dumps({"KPlugin": {"Id": theme_id, "Name": name, "Version": "1.0"}})
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{theme_id}/metadata.json", meta)
        zf.writestr(f"{theme_id}/contents/defaults", "[kdeglobals][General]\nColorScheme=Breeze\n")
        zf.writestr(f"{theme_id}/contents_marker.txt", marker)
    return zip_path


class _FakeHTTPResponse:
    """Deterministic in-memory HTTP response for real-filesystem downloader streaming tests."""

    def __init__(self, chunks: list[bytes], headers: dict[str, str] | None = None, status: int = 200) -> None:
        self._chunks = list(chunks)
        self._idx = 0
        self._headers = headers or {}
        self._status = status

    def getcode(self) -> int:
        return self._status

    @property
    def headers(self) -> dict[str, str]:
        return self._headers

    def read(self, _size: int = -1) -> bytes:
        if self._idx >= len(self._chunks):
            return b""
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *args) -> bool:
        return False


def test_c2_symlinked_tmpdir_ignored_by_install_and_download(tmp_path: Path, monkeypatch) -> None:
    """c.2 #1: Symlinked TMPDIR does not influence staging location for install_from_archive()
    or download_and_install(); both stage inside the pinned install root and leave TMPDIR untouched."""
    import tempfile

    outside_tmp = tmp_path / "outside_tmpdir_target"
    outside_tmp.mkdir()
    sym_tmpdir = tmp_path / "sym_tmpdir"
    sym_tmpdir.symlink_to(outside_tmp, target_is_directory=True)

    monkeypatch.setenv("TMPDIR", str(sym_tmpdir))
    orig_tempdir = tempfile.tempdir
    tempfile.tempdir = None
    try:
        install_dir = tmp_path / "look-and-feel"
        install_dir.mkdir()
        installer = ThemeInstaller(user_install_dir=install_dir, safe_mode=False)

        tar_path = _build_valid_theme_tar(tmp_path / "c2_local.tar.gz", "org.c2.local", "LOCAL_STAGE")
        ok1, msg1, meta1 = installer.install_from_archive(tar_path)
        assert ok1 is True and meta1 is not None, msg1
        assert (install_dir / "org.c2.local" / "contents_marker.txt").read_text(encoding="utf-8") == "LOCAL_STAGE"
        assert list(outside_tmp.iterdir()) == []
        assert [p.name for p in install_dir.iterdir() if p.name.startswith(".")] == []

        dl_tar = _build_valid_theme_tar(tmp_path / "c2_dl.tar.gz", "org.c2.downloaded", "DL_STAGE")
        dl_bytes = dl_tar.read_bytes()
        resp = _FakeHTTPResponse(
            [dl_bytes[:512], dl_bytes[512:]],
            headers={"Content-Length": str(len(dl_bytes))},
        )
        with patch.object(installer.downloader._opener, "open", return_value=resp):
            ok2, msg2, meta2 = installer.download_and_install(
                "https://example.invalid/theme.tar.gz", theme_id="org.c2.downloaded"
            )
        assert ok2 is True and meta2 is not None, msg2
        assert (install_dir / "org.c2.downloaded" / "contents_marker.txt").read_text(encoding="utf-8") == "DL_STAGE"
        assert list(outside_tmp.iterdir()) == []
        assert [p.name for p in install_dir.iterdir() if p.name.startswith(".")] == []
    finally:
        tempfile.tempdir = orig_tempdir


def test_c2_staging_created_in_pinned_root_mode_0700_same_dev(tmp_path: Path) -> None:
    """c.2 #2: Extraction, promotion, and download staging directories are created inside the
    pinned install root with mode 0o700 and identical st_dev, and cleaned up on completion."""
    import plasmaforge.core.theme_installer as ti_mod

    install_dir = tmp_path / "look-and-feel"
    install_dir.mkdir()
    root_dev = os.stat(install_dir).st_dev

    tar_path = _build_valid_theme_tar(tmp_path / "c2_stage_mode.tar.gz", "org.c2.stagemode", "MODE_OK")
    tar_bytes = tar_path.read_bytes()

    observed_extract_modes: list[tuple[str, int, int]] = []
    observed_staging_modes: list[tuple[str, int, int]] = []
    observed_download_modes: list[tuple[str, int, int]] = []

    real_copy_tree = ti_mod.copy_tree_dir_fd

    def _spy_copy_tree(src_fd, dst_fd, **kwargs):
        for p in install_dir.iterdir():
            st = os.lstat(p)
            if p.name.startswith(".extract_"):
                observed_extract_modes.append((p.name, stat.S_IMODE(st.st_mode), st.st_dev))
            elif p.name.startswith(".staging_"):
                observed_staging_modes.append((p.name, stat.S_IMODE(st.st_mode), st.st_dev))
            elif p.name.startswith(".download_"):
                observed_download_modes.append((p.name, stat.S_IMODE(st.st_mode), st.st_dev))
        return real_copy_tree(src_fd, dst_fd, **kwargs)

    installer = ThemeInstaller(user_install_dir=install_dir, safe_mode=False)
    resp = _FakeHTTPResponse([tar_bytes], headers={"Content-Length": str(len(tar_bytes))})
    with patch.object(ti_mod, "copy_tree_dir_fd", side_effect=_spy_copy_tree):
        with patch.object(installer.downloader._opener, "open", return_value=resp):
            ok, msg, _ = installer.download_and_install("https://example.invalid/stage.tar.gz")

    assert ok is True, msg
    assert len(observed_extract_modes) == 1
    assert observed_extract_modes[0][1] == 0o700 and observed_extract_modes[0][2] == root_dev
    assert len(observed_staging_modes) == 1
    assert observed_staging_modes[0][1] == 0o700 and observed_staging_modes[0][2] == root_dev
    assert len(observed_download_modes) == 1
    assert observed_download_modes[0][1] == 0o700 and observed_download_modes[0][2] == root_dev

    # Final installed theme is 0o755 and zero hidden staging directories remain
    final_st = os.lstat(install_dir / "org.c2.stagemode")
    assert stat.S_IMODE(final_st.st_mode) == 0o755
    assert [p.name for p in install_dir.iterdir() if p.name.startswith(".")] == []


def test_c2_staging_cleanup_on_extraction_failure(tmp_path: Path) -> None:
    """c.2 #3: Failed extraction (malicious, corrupted, or limit violation) removes its
    in-root .extract_* staging directory completely."""
    import io

    install_dir = tmp_path / "look-and-feel"
    install_dir.mkdir()
    installer = ThemeInstaller(user_install_dir=install_dir, safe_mode=False)

    # Malicious symlink tar
    bad_tar = tmp_path / "bad_sym.tar.gz"
    with tarfile.open(bad_tar, "w:gz") as tf:
        data = b"ok"
        ti = tarfile.TarInfo("pkg/good.txt")
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))
        sym = tarfile.TarInfo("pkg/escape")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/etc/passwd"
        tf.addfile(sym)

    # Corrupted archive
    corrupt = tmp_path / "corrupt.tar.gz"
    corrupt.write_bytes(b"NOT_A_VALID_ARCHIVE_BYTES_1234567890")

    for archive in (bad_tar, corrupt):
        ok, _msg, meta = installer.install_from_archive(archive)
        assert ok is False and meta is None
        assert list(install_dir.iterdir()) == []


def test_c2_staging_cleanup_on_install_and_rollback_failure(tmp_path: Path) -> None:
    """c.2 #4: Both install failure (before/during swap) and rollback failure clean up
    .extract_* and .staging_* directories inside the pinned install root."""
    install_dir = tmp_path / "look-and-feel"
    install_dir.mkdir()
    theme_id = "org.c2.rbclean"
    tar_v2 = _build_valid_theme_tar(tmp_path / "c2_rb_v2.tar.gz", theme_id, "V2_DATA")

    # Seed existing V1
    existing = install_dir / theme_id
    existing.mkdir()
    (existing / "metadata.json").write_text(
        json.dumps({"KPlugin": {"Id": theme_id, "Name": "Old V1"}}), encoding="utf-8"
    )
    (existing / "sentinel.txt").write_text("KEEP_V1", encoding="utf-8")

    installer = ThemeInstaller(user_install_dir=install_dir, safe_mode=False)
    orig_rename = os.rename

    # Case A: swap fails and rollback succeeds -> zero hidden dirs remain
    def _fail_swap(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if str(src).startswith(".staging_") and dst == theme_id:
            raise OSError("simulated swap failure")
        return orig_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    with patch("os.rename", side_effect=_fail_swap):
        ok_a, msg_a, _ = installer.install_from_archive(tar_v2, force_overwrite=True)
    assert ok_a is False and "automatically restored" in msg_a.lower(), msg_a
    assert [p.name for p in install_dir.iterdir()] == [theme_id]

    # Case B: swap fails AND backup restore rename also fails -> ROLLBACK FAILED surfaced,
    # and .extract_* and .staging_* are STILL cleaned up (only .backup_* preserved for manual recovery)
    def _fail_swap_and_restore(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if str(src).startswith(".staging_") and dst == theme_id:
            raise OSError("simulated swap failure")
        if str(src).startswith(".backup_") and dst == theme_id:
            raise OSError("simulated restore failure")
        return orig_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    with patch("os.rename", side_effect=_fail_swap_and_restore):
        ok_b, msg_b, _ = installer.install_from_archive(tar_v2, force_overwrite=True)
    assert ok_b is False and "rollback failed" in msg_b.lower(), msg_b
    remaining = [p.name for p in install_dir.iterdir()]
    assert not any(n.startswith(".extract_") or n.startswith(".staging_") for n in remaining), remaining
    assert any(n.startswith(".backup_") for n in remaining), remaining


def test_c2_archive_final_symlink_rejected(tmp_path: Path) -> None:
    """c.2 #5: An archive input whose final component is a symlink is rejected via O_NOFOLLOW."""
    from plasmaforge.core.theme_installer import ThemeSecurityViolationError

    real_tar = _build_valid_theme_tar(tmp_path / "real_archive.tar.gz", "org.c2.sym", "REAL")
    sym_tar = tmp_path / "symlink_archive.tar.gz"
    sym_tar.symlink_to(real_tar)

    install_dir = tmp_path / "look-and-feel"
    install_dir.mkdir()
    installer = ThemeInstaller(user_install_dir=install_dir, safe_mode=False)

    with pytest.raises(ThemeSecurityViolationError) as exc_info:
        installer.safe_extract_archive(sym_tar, tmp_path / "ext_sym")
    assert "symbolic link" in str(exc_info.value).lower()

    ok, msg, meta = installer.install_from_archive(sym_tar)
    assert ok is False and meta is None and "symbolic link" in msg.lower(), msg
    assert list(install_dir.iterdir()) == []


def test_c2_archive_under_symlinked_ancestor_allowed(tmp_path: Path) -> None:
    """c.2 #6: A regular archive file located inside a directory with a symlinked ancestor
    (e.g. symlinked ~/Downloads) is accepted and installed cleanly."""
    real_downloads = tmp_path / "real_downloads"
    real_downloads.mkdir()
    real_tar = _build_valid_theme_tar(real_downloads / "theme.tar.gz", "org.c2.downloads", "ANC_OK")

    sym_downloads = tmp_path / "sym_downloads"
    sym_downloads.symlink_to(real_downloads, target_is_directory=True)
    archive_via_sym_ancestor = sym_downloads / "theme.tar.gz"

    install_dir = tmp_path / "look-and-feel"
    install_dir.mkdir()
    installer = ThemeInstaller(user_install_dir=install_dir, safe_mode=False)

    ok, msg, meta = installer.install_from_archive(archive_via_sym_ancestor)
    assert ok is True and meta is not None and meta.id == "org.c2.downloads", msg
    assert (install_dir / "org.c2.downloads" / "contents_marker.txt").read_text(encoding="utf-8") == "ANC_OK"


def test_c2_archive_replaced_after_open_reads_original_inode(tmp_path: Path) -> None:
    """c.2 #7: Replacing the archive file on disk immediately after _open_archive_input_fd()
    does NOT redirect format detection or extraction to the replacement file."""
    theme_id = "org.c2.inode"
    orig_tar = _build_valid_theme_tar(tmp_path / "swap_target.tar.gz", theme_id, "ORIGINAL_INODE")
    evil_tar = _build_valid_theme_tar(tmp_path / "evil_replacement.tar.gz", theme_id, "REPLACED_EVIL")

    install_dir = tmp_path / "look-and-feel"
    install_dir.mkdir()
    installer = ThemeInstaller(user_install_dir=install_dir, safe_mode=False)

    real_open = installer._open_archive_input_fd
    swapped = {"done": False}

    def _swap_after_open(path, **kwargs):
        fd, size = real_open(path, **kwargs)
        if not swapped["done"] and Path(path) == orig_tar:
            swapped["done"] = True
            os.replace(evil_tar, orig_tar)
        return fd, size

    with patch.object(installer, "_open_archive_input_fd", side_effect=_swap_after_open):
        ok, msg, meta = installer.install_from_archive(orig_tar)

    assert swapped["done"] is True
    assert ok is True and meta is not None, msg
    # Installer parsed the originally opened inode, NOT the replacement file now at orig_tar
    assert (install_dir / theme_id / "contents_marker.txt").read_text(encoding="utf-8") == "ORIGINAL_INODE"


def test_c2_non_regular_archive_input_rejected_dir_and_fifo(tmp_path: Path) -> None:
    """c.2 #8: Directories and real FIFOs (named pipes) are rejected immediately without hanging."""
    from plasmaforge.core.theme_installer import ThemeSecurityViolationError

    install_dir = tmp_path / "look-and-feel"
    install_dir.mkdir()
    installer = ThemeInstaller(user_install_dir=install_dir, safe_mode=False)

    dir_input = tmp_path / "not_an_archive_dir"
    dir_input.mkdir()
    with pytest.raises(ThemeSecurityViolationError):
        installer.safe_extract_archive(dir_input, tmp_path / "ext_dir")
    ok_d, msg_d, _ = installer.install_from_archive(dir_input)
    assert ok_d is False and ("directory" in msg_d.lower() or "regular file" in msg_d.lower()), msg_d

    fifo_input = tmp_path / "archive_pipe.fifo"
    os.mkfifo(fifo_input)
    with pytest.raises(ThemeSecurityViolationError):
        installer.safe_extract_archive(fifo_input, tmp_path / "ext_fifo")
    ok_f, msg_f, _ = installer.install_from_archive(fifo_input)
    assert ok_f is False and "regular file" in msg_f.lower(), msg_f
    assert list(install_dir.iterdir()) == []


def test_c2_max_archive_input_size_rejected(tmp_path: Path) -> None:
    """c.2 #9: Archives exceeding max_archive_input_bytes are rejected via fstat() before parsing."""
    from plasmaforge.core.theme_installer import ArchiveLimits, ThemeSecurityViolationError

    tar_path = _build_valid_theme_tar(tmp_path / "c2_oversize.tar.gz", "org.c2.big", "X" * 2048)
    actual_size = tar_path.stat().st_size
    assert actual_size > 128

    limits = ArchiveLimits(max_archive_input_bytes=actual_size - 1)
    install_dir = tmp_path / "look-and-feel"
    install_dir.mkdir()
    installer = ThemeInstaller(user_install_dir=install_dir, safe_mode=False, limits=limits)

    with pytest.raises(ThemeSecurityViolationError) as exc_info:
        installer.safe_extract_archive(tar_path, tmp_path / "ext_oversize")
    assert "exceeds maximum allowed limit" in str(exc_info.value).lower()

    ok, msg, _ = installer.install_from_archive(tar_path)
    assert ok is False and "exceeds maximum allowed limit" in msg.lower(), msg
    assert list(install_dir.iterdir()) == []


def test_c2_download_byte_limit_enforced_during_streaming(tmp_path: Path) -> None:
    """c.2 #10: Download byte cap rejects oversized Content-Length before writing AND aborts
    chunked/forged streams BEFORE writing bytes beyond the limit, removing partial files."""
    from plasmaforge.core.theme_installer import ArchiveLimits, ThemeDownloader, ThemeSecurityViolationError

    dl_dir = tmp_path / "dl_test"
    dl_dir.mkdir()
    downloader = ThemeDownloader(max_download_bytes=1024)

    # Case A: Oversized Content-Length header -> rejected before creating target file
    target_a = dl_dir / "header_over.archive"
    resp_a = _FakeHTTPResponse([b"A" * 100], headers={"Content-Length": "4096"})
    with patch.object(downloader._opener, "open", return_value=resp_a):
        with pytest.raises(ThemeSecurityViolationError) as exc_a:
            downloader.download_to_file("https://example.invalid/a", target_a)
    assert "exceeds maximum allowed limit" in str(exc_a.value).lower()
    assert not target_a.exists()

    # Case B: Missing / forged Content-Length with stream exceeding cap -> aborted BEFORE writing excess
    target_b = dl_dir / "stream_over.archive"
    written_total = {"bytes": 0}
    orig_fdopen = os.fdopen

    class _CountingFile:
        def __init__(self, inner):
            self._inner = inner

        def write(self, data):
            written_total["bytes"] += len(data)
            assert written_total["bytes"] <= 1024, "Wrote bytes beyond max_download_bytes!"
            return self._inner.write(data)

        def close(self):
            return self._inner.close()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

    resp_b = _FakeHTTPResponse([b"X" * 600, b"Y" * 600], headers={"Content-Length": "500"})
    with patch.object(downloader._opener, "open", return_value=resp_b):
        with patch("os.fdopen", side_effect=lambda fd, mode="r", *a, **kw: _CountingFile(orig_fdopen(fd, mode, *a, **kw))):
            with pytest.raises(ThemeSecurityViolationError) as exc_b:
                downloader.download_to_file("https://example.invalid/b", target_b)
    assert "exceeded maximum allowed size limit" in str(exc_b.value).lower()
    assert written_total["bytes"] == 600
    assert not target_b.exists()

    # Case C: End-to-end download_and_install() cleans up .download_* staging on limit violation
    install_dir = tmp_path / "look-and-feel"
    install_dir.mkdir()
    installer = ThemeInstaller(
        user_install_dir=install_dir,
        safe_mode=False,
        limits=ArchiveLimits(max_download_bytes=512),
    )
    resp_c = _FakeHTTPResponse([b"Z" * 300, b"Z" * 300], headers={})
    with patch.object(installer.downloader._opener, "open", return_value=resp_c):
        ok_c, msg_c, meta_c = installer.download_and_install("https://example.invalid/big.tar.gz")
    assert ok_c is False and meta_c is None and "maximum allowed size limit" in msg_c.lower(), msg_c
    assert list(install_dir.iterdir()) == []


def test_c2_member_count_limit_tar_and_zip(tmp_path: Path) -> None:
    """c.2 #11: TAR and ZIP archives exceeding max_archive_members are rejected before extracting files."""
    import io
    import zipfile

    from plasmaforge.core.theme_installer import ArchiveLimits, ThemeSecurityViolationError

    limits = ArchiveLimits(max_archive_members=5)
    installer = ThemeInstaller(user_install_dir=tmp_path / "laf", safe_mode=False, limits=limits)

    # TAR with 6 members
    many_tar = tmp_path / "many.tar.gz"
    with tarfile.open(many_tar, "w:gz") as tf:
        for i in range(6):
            payload = f"file-{i}".encode("utf-8")
            ti = tarfile.TarInfo(f"pkg/f{i}.txt")
            ti.size = len(payload)
            tf.addfile(ti, io.BytesIO(payload))

    ext_tar = tmp_path / "ext_many_tar"
    with pytest.raises(ThemeSecurityViolationError) as exc_t:
        installer.safe_extract_archive(many_tar, ext_tar)
    assert "member count" in str(exc_t.value).lower()
    assert list(ext_tar.iterdir()) == []

    # ZIP with 6 members
    many_zip = tmp_path / "many.zip"
    with zipfile.ZipFile(many_zip, "w") as zf:
        for i in range(6):
            zf.writestr(f"pkg/f{i}.txt", f"file-{i}")

    ext_zip = tmp_path / "ext_many_zip"
    with pytest.raises(ThemeSecurityViolationError) as exc_z:
        installer.safe_extract_archive(many_zip, ext_zip)
    assert "member count" in str(exc_z.value).lower()
    assert list(ext_zip.iterdir()) == []


def test_c2_individual_extracted_file_size_limit_tar_and_zip(tmp_path: Path) -> None:
    """c.2 #12: Individual extracted file exceeding max_extracted_file_bytes is rejected in TAR and ZIP."""
    import io
    import zipfile

    from plasmaforge.core.theme_installer import ArchiveLimits, ThemeSecurityViolationError

    limits = ArchiveLimits(max_extracted_file_bytes=1024, max_total_extracted_bytes=100_000)
    installer = ThemeInstaller(user_install_dir=tmp_path / "laf", safe_mode=False, limits=limits)
    payload = os.urandom(2048)

    big_tar = tmp_path / "big_file.tar"
    with tarfile.open(big_tar, "w") as tf:
        ti = tarfile.TarInfo("pkg/big.bin")
        ti.size = len(payload)
        tf.addfile(ti, io.BytesIO(payload))

    ext_tar = tmp_path / "ext_big_tar"
    with pytest.raises(ThemeSecurityViolationError) as exc_t:
        installer.safe_extract_archive(big_tar, ext_tar)
    assert "maximum extracted file size" in str(exc_t.value).lower()
    assert list(ext_tar.iterdir()) == []

    big_zip = tmp_path / "big_file.zip"
    with zipfile.ZipFile(big_zip, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("pkg/big.bin", payload)

    ext_zip = tmp_path / "ext_big_zip"
    with pytest.raises(ThemeSecurityViolationError) as exc_z:
        installer.safe_extract_archive(big_zip, ext_zip)
    assert "maximum extracted file size" in str(exc_z.value).lower()
    assert list(ext_zip.iterdir()) == []


def test_c2_total_extracted_size_limit_tar_and_zip(tmp_path: Path) -> None:
    """c.2 #13: Cumulative extracted bytes across multiple valid-sized files exceeding
    max_total_extracted_bytes are rejected in both TAR and ZIP."""
    import io
    import zipfile

    from plasmaforge.core.theme_installer import ArchiveLimits, ThemeSecurityViolationError

    limits = ArchiveLimits(max_extracted_file_bytes=2048, max_total_extracted_bytes=3000)
    installer = ThemeInstaller(user_install_dir=tmp_path / "laf", safe_mode=False, limits=limits)
    chunk_a = os.urandom(1800)
    chunk_b = os.urandom(1800)

    tot_tar = tmp_path / "tot.tar"
    with tarfile.open(tot_tar, "w") as tf:
        for name, data in (("pkg/a.bin", chunk_a), ("pkg/b.bin", chunk_b)):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))

    ext_tar = tmp_path / "ext_tot_tar"
    with pytest.raises(ThemeSecurityViolationError) as exc_t:
        installer.safe_extract_archive(tot_tar, ext_tar)
    assert "total" in str(exc_t.value).lower()
    assert list(ext_tar.iterdir()) == []

    tot_zip = tmp_path / "tot.zip"
    with zipfile.ZipFile(tot_zip, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("pkg/a.bin", chunk_a)
        zf.writestr("pkg/b.bin", chunk_b)

    ext_zip = tmp_path / "ext_tot_zip"
    with pytest.raises(ThemeSecurityViolationError) as exc_z:
        installer.safe_extract_archive(tot_zip, ext_zip)
    assert "total" in str(exc_z.value).lower()
    assert list(ext_zip.iterdir()) == []


def test_c2_compression_ratio_limit_tar_and_zip(tmp_path: Path) -> None:
    """c.2 #14: Highly-compressible TAR.GZ and ZIP payloads exceeding max_compression_ratio
    are rejected under default limits (9 MiB zeros >= 8 MiB floor) without leaving extracted files."""
    import io
    import zipfile

    from plasmaforge.core.theme_installer import ThemeSecurityViolationError

    # 9 MiB of zeros compresses to ~9 KB (~1000x ratio, well above default 100x and >= 8 MiB floor)
    bomb_data = b"\x00" * (9 * 1024 * 1024)
    installer = ThemeInstaller(user_install_dir=tmp_path / "laf", safe_mode=False)

    bomb_tar = tmp_path / "bomb.tar.gz"
    with tarfile.open(bomb_tar, "w:gz") as tf:
        ti = tarfile.TarInfo("pkg/zeros.bin")
        ti.size = len(bomb_data)
        tf.addfile(ti, io.BytesIO(bomb_data))

    ext_tar = tmp_path / "ext_bomb_tar"
    with pytest.raises(ThemeSecurityViolationError) as exc_t:
        installer.safe_extract_archive(bomb_tar, ext_tar)
    assert "compression ratio" in str(exc_t.value).lower()
    assert list(ext_tar.iterdir()) == []

    bomb_zip = tmp_path / "bomb.zip"
    with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("pkg/zeros.bin", bomb_data)

    ext_zip = tmp_path / "ext_bomb_zip"
    with pytest.raises(ThemeSecurityViolationError) as exc_z:
        installer.safe_extract_archive(bomb_zip, ext_zip)
    assert "compression ratio" in str(exc_z.value).lower()
    assert list(ext_zip.iterdir()) == []


def test_c2_duplicate_normalized_paths_rejected_tar_and_zip(tmp_path: Path) -> None:
    """c.2 #15: Duplicate normalized file and directory paths (e.g. pkg/a.txt & pkg/./a.txt,
    pkg//a.txt, pkg/ & ./pkg/) are rejected symmetrically in TAR and ZIP without overwriting."""
    import io
    import zipfile

    from plasmaforge.core.theme_installer import ThemeSecurityViolationError

    installer = ThemeInstaller(user_install_dir=tmp_path / "laf", safe_mode=False)

    # 1. Duplicate normalized files in TAR
    dup_tar = tmp_path / "dup_file.tar.gz"
    with tarfile.open(dup_tar, "w:gz") as tf:
        for name, data in (("pkg/a.txt", b"first"), ("pkg/./a.txt", b"second")):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    ext_dt = tmp_path / "ext_dup_tar"
    with pytest.raises(ThemeSecurityViolationError) as exc_dt:
        installer.safe_extract_archive(dup_tar, ext_dt)
    assert "duplicate" in str(exc_dt.value).lower()
    assert list(ext_dt.iterdir()) == []

    # 2. Duplicate normalized directories in TAR
    dup_dir_tar = tmp_path / "dup_dir.tar.gz"
    with tarfile.open(dup_dir_tar, "w:gz") as tf:
        for dname in ("pkg/", "./pkg/"):
            ti = tarfile.TarInfo(dname)
            ti.type = tarfile.DIRTYPE
            tf.addfile(ti)
    ext_ddt = tmp_path / "ext_dup_dir_tar"
    with pytest.raises(ThemeSecurityViolationError) as exc_ddt:
        installer.safe_extract_archive(dup_dir_tar, ext_ddt)
    assert "duplicate" in str(exc_ddt.value).lower()
    assert list(ext_ddt.iterdir()) == []

    # 3. Duplicate normalized files in ZIP
    dup_zip = tmp_path / "dup_file.zip"
    with zipfile.ZipFile(dup_zip, "w") as zf:
        zf.writestr("pkg/a.txt", "first")
        zf.writestr("pkg//a.txt", "second")
    ext_dz = tmp_path / "ext_dup_zip"
    with pytest.raises(ThemeSecurityViolationError) as exc_dz:
        installer.safe_extract_archive(dup_zip, ext_dz)
    assert "duplicate" in str(exc_dz.value).lower()
    assert list(ext_dz.iterdir()) == []

    # 4. Duplicate normalized directories in ZIP
    dup_dir_zip = tmp_path / "dup_dir.zip"
    with zipfile.ZipFile(dup_dir_zip, "w") as zf:
        zf.writestr("pkg/", "")
        zf.writestr("./pkg/", "")
    ext_ddz = tmp_path / "ext_dup_dir_zip"
    with pytest.raises(ThemeSecurityViolationError) as exc_ddz:
        installer.safe_extract_archive(dup_dir_zip, ext_ddz)
    assert "duplicate" in str(exc_ddz.value).lower()
    assert list(ext_ddz.iterdir()) == []


def test_c2_file_directory_path_conflicts_rejected_tar_and_zip(tmp_path: Path) -> None:
    """c.2 #16: File/directory conflicts in all four directions (file vs dir, dir vs file,
    file used as parent of another entry, file colliding with implicit parent dir) are
    rejected symmetrically in both TAR and ZIP."""
    import io
    import zipfile

    from plasmaforge.core.theme_installer import ThemeSecurityViolationError

    installer = ThemeInstaller(user_install_dir=tmp_path / "laf", safe_mode=False)

    # Each case is list of (name, is_dir)
    conflict_cases = [
        ("file_then_dir", [("pkg/item", False), ("pkg/item/", True)]),
        ("dir_then_file", [("pkg/item/", True), ("pkg/item", False)]),
        ("file_as_parent", [("pkg/item", False), ("pkg/item/child.txt", False)]),
        ("implicit_dir_then_file", [("pkg/item/child.txt", False), ("pkg/item", False)]),
    ]

    for case_name, entries in conflict_cases:
        # TAR
        c_tar = tmp_path / f"conflict_{case_name}.tar.gz"
        with tarfile.open(c_tar, "w:gz") as tf:
            for name, is_dir in entries:
                ti = tarfile.TarInfo(name)
                if is_dir:
                    ti.type = tarfile.DIRTYPE
                    tf.addfile(ti)
                else:
                    payload = b"data"
                    ti.size = len(payload)
                    tf.addfile(ti, io.BytesIO(payload))
        ext_t = tmp_path / f"ext_conflict_tar_{case_name}"
        with pytest.raises(ThemeSecurityViolationError) as exc_t:
            installer.safe_extract_archive(c_tar, ext_t)
        assert "conflict" in str(exc_t.value).lower(), (case_name, str(exc_t.value))
        assert list(ext_t.iterdir()) == []

        # ZIP
        c_zip = tmp_path / f"conflict_{case_name}.zip"
        with zipfile.ZipFile(c_zip, "w") as zf:
            for name, is_dir in entries:
                zf.writestr(name, "" if is_dir else "data")
        ext_z = tmp_path / f"ext_conflict_zip_{case_name}"
        with pytest.raises(ThemeSecurityViolationError) as exc_z:
            installer.safe_extract_archive(c_zip, ext_z)
        assert "conflict" in str(exc_z.value).lower(), (case_name, str(exc_z.value))
        assert list(ext_z.iterdir()) == []


def test_c2_descriptor_cleanup_after_every_failure_class(tmp_path: Path) -> None:
    """c.2 #17: Every A.5.1c.2 failure class closes all opened file descriptors with zero FD leaks."""
    import io
    import zipfile

    from plasmaforge.core.theme_installer import ArchiveLimits, ThemeSecurityViolationError

    assert os.path.isdir("/proc/self/fd"), "FD leak verification requires /proc/self/fd on Linux"

    install_dir = tmp_path / "laf_fd"
    install_dir.mkdir()
    limits = ArchiveLimits(
        max_download_bytes=512,
        max_archive_input_bytes=4096,
        max_archive_members=4,
        max_extracted_file_bytes=1024,
        max_total_extracted_bytes=1500,
        max_compression_ratio=20.0,
        compression_ratio_min_bytes=1024,
    )
    installer = ThemeInstaller(user_install_dir=install_dir, safe_mode=False, limits=limits)

    # Prepare failure fixtures
    valid_tar = _build_valid_theme_tar(tmp_path / "fd_valid.tar.gz", "org.c2.fd", "OK")
    sym_archive = tmp_path / "fd_sym.tar.gz"
    sym_archive.symlink_to(valid_tar)

    fifo_archive = tmp_path / "fd_pipe.fifo"
    os.mkfifo(fifo_archive)

    oversize_archive = tmp_path / "fd_oversize.bin"
    oversize_archive.write_bytes(b"A" * 5000)

    corrupt_archive = tmp_path / "fd_corrupt.bin"
    corrupt_archive.write_bytes(b"CORRUPT_ARCHIVE")

    dup_tar = tmp_path / "fd_dup.tar.gz"
    with tarfile.open(dup_tar, "w:gz") as tf:
        for nm in ("pkg/x.txt", "pkg/./x.txt"):
            ti = tarfile.TarInfo(nm)
            ti.size = 2
            tf.addfile(ti, io.BytesIO(b"ab"))

    conflict_zip = tmp_path / "fd_conflict.zip"
    with zipfile.ZipFile(conflict_zip, "w") as zf:
        zf.writestr("pkg/x", "a")
        zf.writestr("pkg/x/y", "b")

    bomb_zip = tmp_path / "fd_bomb.zip"
    with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("pkg/z.bin", b"\x00" * 65536)

    many_tar = tmp_path / "fd_many.tar.gz"
    with tarfile.open(many_tar, "w:gz") as tf:
        for i in range(6):
            ti = tarfile.TarInfo(f"pkg/f{i}")
            ti.size = 1
            tf.addfile(ti, io.BytesIO(b"1"))

    # Warm up before taking baseline FD count
    fd_baseline = len(os.listdir("/proc/self/fd"))

    for _ in range(4):
        for bad_archive in (
            sym_archive,
            fifo_archive,
            tmp_path,
            oversize_archive,
            corrupt_archive,
            dup_tar,
            conflict_zip,
            bomb_zip,
            many_tar,
            tmp_path / "does_not_exist.tar.gz",
        ):
            ok, _msg, _ = installer.install_from_archive(bad_archive)
            assert ok is False

        # Download size cap failure
        resp = _FakeHTTPResponse([b"D" * 400, b"D" * 400], headers={})
        with patch.object(installer.downloader._opener, "open", return_value=resp):
            ok_dl, _msg_dl, _ = installer.download_and_install("https://example.invalid/over.tar.gz")
            assert ok_dl is False

        # Swap failure rollback
        orig_rename = os.rename

        def _fail_swap(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
            if str(src).startswith(".staging_"):
                raise OSError("boom")
            return orig_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

        with patch("os.rename", side_effect=_fail_swap):
            ok_sw, _msg_sw, _ = installer.install_from_archive(valid_tar)
            assert ok_sw is False

    assert list(install_dir.iterdir()) == []
    fd_after = len(os.listdir("/proc/self/fd"))
    assert fd_after <= fd_baseline, f"File descriptor leak detected: baseline={fd_baseline}, after={fd_after}"


# ==============================================================================
# Phase 11.2.2-A.5.1c.2 Closure — C2-AUD-1 through C2-AUD-8 Regression Tests
# ==============================================================================


def test_c2_aud1_https_only_url_validation_and_opener_handlers(tmp_path: Path) -> None:
    """C2-AUD-1: Reject non-HTTPS / malformed URLs before any network or FS operation, and verify
    the production OpenerDirector installs ONLY HTTPS-safe handlers (no HTTP/File/FTP/Data)."""
    import urllib.request
    from unittest.mock import MagicMock

    from plasmaforge.core.theme_installer import (
        ThemeDownloader,
        ThemeSecurityViolationError,
        _RejectUnsupportedSchemeHandler,
        _StrictHTTPSRedirectHandler,
        build_strict_https_opener,
    )

    # 1. Verify default production opener handler allowlist
    default_dl = ThemeDownloader()
    handlers = default_dl._opener.handlers
    handler_types = [type(h) for h in handlers]
    assert urllib.request.HTTPSHandler in handler_types
    assert _StrictHTTPSRedirectHandler in handler_types
    assert urllib.request.HTTPDefaultErrorHandler in handler_types
    assert urllib.request.HTTPErrorProcessor in handler_types
    assert _RejectUnsupportedSchemeHandler in handler_types

    for forbidden in (
        urllib.request.HTTPHandler,
        urllib.request.FileHandler,
        urllib.request.FTPHandler,
        urllib.request.DataHandler,
        urllib.request.UnknownHandler,
    ):
        assert not any(isinstance(h, forbidden) for h in handlers), (
            f"Forbidden handler {forbidden.__name__} found in production opener: {handler_types}"
        )

    # Direct opener call with non-HTTPS scheme is rejected by defense-in-depth handler
    strict_opener = build_strict_https_opener()
    for bad_direct in ("http://example.invalid/a", "file:///etc/passwd", "ftp://example.invalid/a", "data:text/plain,x"):
        with pytest.raises(ThemeSecurityViolationError):
            strict_opener.open(bad_direct)

    # 2. Invalid URLs rejected BEFORE any network or filesystem operation
    spy_opener = MagicMock()
    dl = ThemeDownloader(opener=spy_opener)
    uncreated_dir = tmp_path / "must_not_be_created"
    target_file = uncreated_dir / "pkg.tar.gz"

    bad_urls = [
        "",
        "http://example.invalid/theme.tar.gz",
        "HTTP://example.invalid/theme.tar.gz",
        "file:///etc/passwd",
        "ftp://example.invalid/theme.tar.gz",
        "data:application/octet-stream;base64,AA==",
        "https:///no-host/path.tar.gz",
        "https://",
        "https://:443/path.tar.gz",
        "https://example.invalid:99999/path.tar.gz",
        "https://example.invalid:notaport/path.tar.gz",
        "https://example.invalid/path\r\nInjected: 1",
        " https://example.invalid/leading-space",
        "https://.../dots-only",
        "not-a-url",
    ]
    for bad_url in bad_urls:
        with pytest.raises(ThemeSecurityViolationError):
            dl.download_to_file(bad_url, target_file)
    assert spy_opener.open.call_count == 0
    assert not uncreated_dir.exists()

    # Also verified via ThemeInstaller.download_and_install()
    uncreated_install_root = tmp_path / "install_root_must_not_exist"
    installer = ThemeInstaller(user_install_dir=uncreated_install_root, downloader=dl, safe_mode=False)
    for bad_url in ("http://example.invalid/t.tar.gz", "file:///etc/passwd", "ftp://example.invalid/t.tar.gz"):
        ok, msg, meta = installer.download_and_install(bad_url)
        assert ok is False and meta is None and "https" in msg.lower(), msg
    assert spy_opener.open.call_count == 0
    assert not uncreated_install_root.exists()


def test_c2_aud1_strict_redirect_handler_downgrades_hops_and_valid_https(tmp_path: Path) -> None:
    """C2-AUD-1: Real OpenerDirector + _StrictHTTPSRedirectHandler rejects HTTPS->HTTP/FTP/FILE/DATA
    redirects and >5 redirect hops while allowing valid HTTPS->HTTPS redirects (<=5 hops)."""
    import email.message
    import io
    import urllib.request
    import urllib.response

    from plasmaforge.core.theme_installer import (
        ThemeDownloader,
        ThemeSecurityViolationError,
        _RejectUnsupportedSchemeHandler,
        _StrictHTTPSRedirectHandler,
    )

    def _build_scripted_opener(route_map: dict[str, tuple[int, dict[str, str], bytes]]) -> urllib.request.OpenerDirector:
        class _FakeHTTPSHandler(urllib.request.BaseHandler):
            def https_open(self, req):
                url = req.full_url
                assert url.startswith("https://"), f"Non-HTTPS reached https_open: {url}"
                code, hdr_dict, body = route_map[url]
                msg = email.message.Message()
                for k, v in hdr_dict.items():
                    msg[k] = v
                resp = urllib.response.addinfourl(io.BytesIO(body), msg, url, code=code)
                resp.msg = "OK" if code == 200 else "Redirect"
                return resp

        opener = urllib.request.OpenerDirector()
        opener.add_handler(_FakeHTTPSHandler())
        opener.add_handler(_StrictHTTPSRedirectHandler(max_redirects=5))
        opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
        opener.add_handler(urllib.request.HTTPErrorProcessor())
        opener.add_handler(_RejectUnsupportedSchemeHandler())
        return opener

    dl_dir = tmp_path / "redirects"
    dl_dir.mkdir()

    # 1. HTTPS -> HTTP downgrade rejected (301, 302, 307, 308)
    for code in (301, 302, 307, 308):
        opener = _build_scripted_opener({
            "https://start.invalid/pkg": (code, {"Location": "http://downgraded.invalid/pkg"}, b""),
        })
        dl = ThemeDownloader(opener=opener)
        out = dl_dir / f"downgrade_{code}.archive"
        with pytest.raises(ThemeSecurityViolationError) as exc:
            dl.download_to_file("https://start.invalid/pkg", out)
        assert "non-https" in str(exc.value).lower() or "https" in str(exc.value).lower()
        assert not out.exists()

    # 2. HTTPS -> FTP / FILE / DATA redirects rejected
    for idx, bad_loc in enumerate((
        "ftp://evil.invalid/pkg.tar.gz",
        "file:///etc/passwd",
        "data:text/plain,hello",
        "https:///missing-host",
    )):
        opener = _build_scripted_opener({
            "https://start.invalid/pkg": (302, {"Location": bad_loc}, b""),
        })
        dl = ThemeDownloader(opener=opener)
        out = dl_dir / f"bad_scheme_{idx}.archive"
        with pytest.raises(ThemeSecurityViolationError):
            dl.download_to_file("https://start.invalid/pkg", out)
        assert not out.exists()

    # 3. Valid HTTPS -> HTTPS redirect chain of 5 hops (including relative redirect) succeeds
    valid_routes = {
        "https://start.invalid/hop0": (302, {"Location": "https://cdn1.invalid/hop1"}, b""),
        "https://cdn1.invalid/hop1": (301, {"Location": "/hop2"}, b""),
        "https://cdn1.invalid/hop2": (307, {"Location": "https://cdn2.invalid/hop3"}, b""),
        "https://cdn2.invalid/hop3": (308, {"Location": "https://cdn2.invalid/hop4"}, b""),
        "https://cdn2.invalid/hop4": (302, {"Location": "https://cdn3.invalid/final.tar.gz"}, b""),
        "https://cdn3.invalid/final.tar.gz": (200, {"Content-Length": "11"}, b"VALID_BYTES"),
    }
    dl_ok = ThemeDownloader(opener=_build_scripted_opener(valid_routes))
    out_ok = dl_dir / "ok_5hops.archive"
    assert dl_ok.download_to_file("https://start.invalid/hop0", out_ok) is True
    assert out_ok.read_bytes() == b"VALID_BYTES"
    assert stat.S_IMODE(os.lstat(out_ok).st_mode) == 0o600

    # 4. >5 redirect hops (6 hops) rejected
    too_many_routes = dict(valid_routes)
    too_many_routes["https://cdn3.invalid/final.tar.gz"] = (
        302,
        {"Location": "https://cdn4.invalid/hop6"},
        b"",
    )
    too_many_routes["https://cdn4.invalid/hop6"] = (200, {"Content-Length": "4"}, b"LATE")
    dl_too_many = ThemeDownloader(opener=_build_scripted_opener(too_many_routes))
    out_many = dl_dir / "too_many.archive"
    with pytest.raises(ThemeSecurityViolationError) as exc_many:
        dl_too_many.download_to_file("https://start.invalid/hop0", out_many)
    assert "maximum allowed redirects" in str(exc_many.value).lower()
    assert not out_many.exists()


def test_c2_aud1_download_deadline_content_length_and_store_client_https(tmp_path: Path) -> None:
    """C2-AUD-1: Total download deadline aborts slow-drip streams, Content-Length edge cases are
    handled safely, interrupted streams clean partial files, and KdeStoreClient rejects HTTP URLs."""
    import time
    import urllib.error
    from unittest.mock import MagicMock

    from plasmaforge.core.store_client import KdeStoreClient
    from plasmaforge.core.theme_installer import (
        ThemeDownloader,
        ThemeInstallationError,
        ThemeSecurityViolationError,
    )

    dl_dir = tmp_path / "dl_edge"
    dl_dir.mkdir()

    # 1. Slow-drip total download deadline enforced & partial file cleaned
    class _SlowDripResponse:
        headers = {"Content-Length": "100"}

        def __init__(self):
            self._calls = 0

        def getcode(self):
            return 200

        def read(self, size=-1):
            self._calls += 1
            time.sleep(0.03)
            return b"A" * 10 if self._calls <= 10 else b""

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    slow_opener = MagicMock()
    slow_opener.open.return_value = _SlowDripResponse()
    dl_slow = ThemeDownloader(max_download_seconds=0.05, opener=slow_opener)
    slow_target = dl_dir / "slow.archive"
    with pytest.raises(ThemeInstallationError) as exc_slow:
        dl_slow.download_to_file("https://example.invalid/slow.tar.gz", slow_target)
    assert "timed out" in str(exc_slow.value).lower()
    assert not slow_target.exists()

    # 2. Malformed / negative / missing Content-Length still enforce streaming byte limit
    for idx, hdrs in enumerate(({}, {"Content-Length": "not-an-int"}, {"Content-Length": "-50"}, {"Content-Length": "4"})):
        resp = _FakeHTTPResponse([b"B" * 64, b"B" * 64], headers=hdrs)
        op = MagicMock()
        op.open.return_value = resp
        dl_cap = ThemeDownloader(max_download_bytes=100, opener=op)
        target = dl_dir / f"cl_{idx}.archive"
        with pytest.raises(ThemeSecurityViolationError):
            dl_cap.download_to_file("https://example.invalid/cl.tar.gz", target)
        assert not target.exists()

    # 3. Interrupted stream (mid-download network error) removes partial file
    class _BrokenStreamResponse:
        headers = {}

        def __init__(self):
            self._n = 0

        def getcode(self):
            return 200

        def read(self, size=-1):
            self._n += 1
            if self._n == 1:
                return b"PARTIAL"
            raise urllib.error.URLError("connection reset")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    err_opener = MagicMock()
    err_opener.open.return_value = _BrokenStreamResponse()
    dl_err = ThemeDownloader(opener=err_opener)
    err_target = dl_dir / "interrupted.archive"
    with pytest.raises(ThemeInstallationError):
        dl_err.download_to_file("https://example.invalid/broken.tar.gz", err_target)
    assert not err_target.exists()

    # 4. KdeStoreClient._parse_theme_dict() rejects HTTP/FTP/FILE/malformed download & preview URLs
    client = KdeStoreClient()
    entry = client._parse_theme_dict({
        "id": 4242,
        "name": "Mixed URLs Theme",
        "detailpage": "http://insecure.example/p/4242",
        "previewpic1": "http://insecure.example/p1.png",
        "previewpic2": "https://images.pling.com/safe.png",
        "smallpreviewpic1": "ftp://evil.example/thumb.png",
        "downloadlink1": "http://insecure.example/a.tar.gz",
        "downloadname1": "a.tar.gz",
        "downloadlink2": "file:///etc/passwd",
        "downloadname2": "passwd",
        "downloadlink3": "https:///no-host.tar.gz",
        "downloadname3": "bad.tar.gz",
        "downloadlink4": "https://files.pling.com/safe.tar.gz",
        "downloadname4": "safe.tar.gz",
    })
    assert entry is not None
    assert entry.detail_url == "https://store.kde.org/p/4242"
    assert entry.preview_images == ["https://images.pling.com/safe.png"]
    assert entry.preview_thumbnails == []
    assert [d.url for d in entry.download_items] == ["https://files.pling.com/safe.tar.gz"]
    assert entry.primary_download_url == "https://files.pling.com/safe.tar.gz"


def test_c2_aud2_zip_pass1_rejects_encrypted_unsupported_and_contradictory_before_fs_writes(tmp_path: Path) -> None:
    """C2-AUD-2: Encrypted ZIP entries, unsupported compression methods, and contradictory
    dir/file attributes are rejected in Pass 1 BEFORE any filesystem write occurs; corrupt deflate
    streams convert cleanly to ThemeInstallationError with zero leftover files."""
    import struct
    import zipfile

    from plasmaforge.core.theme_installer import ThemeInstallationError, ThemeSecurityViolationError

    installer = ThemeInstaller(user_install_dir=tmp_path / "laf", safe_mode=False)

    def _assert_rejected_before_fs_writes(zip_path: Path, expected_substr: str) -> None:
        ext_dir = tmp_path / f"ext_{zip_path.stem}"
        with (
            patch.object(installer, "_open_safe_extract_subdir_fd", wraps=installer._open_safe_extract_subdir_fd) as spy_dir,
            patch.object(installer, "_extract_regular_file_safe_fd", wraps=installer._extract_regular_file_safe_fd) as spy_file,
        ):
            with pytest.raises(ThemeSecurityViolationError) as exc:
                installer.safe_extract_archive(zip_path, ext_dir)
        assert expected_substr in str(exc.value).lower(), str(exc.value)
        assert spy_dir.call_count == 0, "Filesystem directory creation occurred before Pass 1 rejection!"
        assert spy_file.call_count == 0, "Filesystem file creation occurred before Pass 1 rejection!"
        assert list(ext_dir.iterdir()) == []

    # 1. Encrypted entry (flag_bits bit 0 set) preceded by a valid entry
    enc_zip = tmp_path / "encrypted.zip"
    with zipfile.ZipFile(enc_zip, "w") as zf:
        zf.writestr("pkg/good.txt", b"ok")
        zf.writestr("pkg/secret.txt", b"classified")
    raw = bytearray(enc_zip.read_bytes())
    # Patch general purpose bit flag (offset +8 in CD header for second entry) to set bit 0 (encrypted)
    cd_second = raw.rfind(b"PK\x01\x02")
    assert cd_second != -1
    cur_flags = struct.unpack_from("<H", raw, cd_second + 8)[0]
    struct.pack_into("<H", raw, cd_second + 8, cur_flags | 0x1)
    enc_zip.write_bytes(bytes(raw))
    _assert_rejected_before_fs_writes(enc_zip, "encrypted")

    # 2. Unsupported compression method (Deflate64 = 9) preceded by valid entry
    unsup_zip = tmp_path / "deflate64.zip"
    with zipfile.ZipFile(unsup_zip, "w") as zf:
        zf.writestr("pkg/good.txt", b"ok")
        zf.writestr("pkg/weird.bin", b"data")
    raw_u = bytearray(unsup_zip.read_bytes())
    cd_u = raw_u.rfind(b"PK\x01\x02")
    struct.pack_into("<H", raw_u, cd_u + 10, 9)  # compression method 9 (Deflate64)
    unsup_zip.write_bytes(bytes(raw_u))
    _assert_rejected_before_fs_writes(unsup_zip, "compression method")

    # 3. Directory entry (trailing slash) with S_IFREG in external_attr
    dir_reg_zip = tmp_path / "dir_with_reg_attr.zip"
    with zipfile.ZipFile(dir_reg_zip, "w") as zf:
        zf.writestr("pkg/good.txt", b"ok")
        zi = zipfile.ZipInfo("pkg/bad_dir/")
        zi.external_attr = (stat.S_IFREG | 0o644) << 16
        zf.writestr(zi, b"")
    _assert_rejected_before_fs_writes(dir_reg_zip, "contradictory")

    # 4. Directory entry (trailing slash) with non-empty payload
    dir_data_zip = tmp_path / "dir_with_payload.zip"
    with zipfile.ZipFile(dir_data_zip, "w") as zf:
        zf.writestr("pkg/good.txt", b"ok")
        zi = zipfile.ZipInfo("pkg/nonempty_dir/")
        zi.external_attr = (stat.S_IFDIR | 0o755) << 16
        zf.writestr(zi, b"hidden payload")
    _assert_rejected_before_fs_writes(dir_data_zip, "contradictory")

    # 5. Non-directory entry (no trailing slash) with S_IFDIR in external_attr (even 0-byte)
    file_dir_zip = tmp_path / "nondir_with_dir_attr.zip"
    with zipfile.ZipFile(file_dir_zip, "w") as zf:
        zf.writestr("pkg/good.txt", b"ok")
        zi = zipfile.ZipInfo("pkg/looks_like_file")
        zi.external_attr = (stat.S_IFDIR | 0o755) << 16
        zf.writestr(zi, b"")
    _assert_rejected_before_fs_writes(file_dir_zip, "contradictory")

    # 6. Non-directory entry with DOS directory bit 0x10
    dos_dir_zip = tmp_path / "nondir_with_dos_dir.zip"
    with zipfile.ZipFile(dos_dir_zip, "w") as zf:
        zf.writestr("pkg/good.txt", b"ok")
        zi = zipfile.ZipInfo("pkg/dos_dir_file")
        zi.external_attr = 0x10
        zf.writestr(zi, b"")
    _assert_rejected_before_fs_writes(dos_dir_zip, "contradictory")

    # 7. Corrupted deflate stream converts cleanly to ThemeInstallationError and leaves zero files
    corrupt_zip = tmp_path / "corrupt_deflate.zip"
    with zipfile.ZipFile(corrupt_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("pkg/first.txt", b"clean")
        zf.writestr("pkg/second.txt", b"payload to corrupt " * 20)
    raw_c = bytearray(corrupt_zip.read_bytes())
    # Corrupt compressed bytes of second local file entry
    lf_second = raw_c.rfind(b"PK\x03\x04")
    assert lf_second != -1
    fname_len, extra_len = struct.unpack_from("<HH", raw_c, lf_second + 26)
    data_start = lf_second + 30 + fname_len + extra_len
    for i in range(data_start, min(data_start + 16, len(raw_c))):
        raw_c[i] ^= 0xFF
    corrupt_zip.write_bytes(bytes(raw_c))
    ext_corrupt = tmp_path / "ext_corrupt_zip"
    with pytest.raises(ThemeInstallationError):
        installer.safe_extract_archive(corrupt_zip, ext_corrupt)
    assert list(ext_corrupt.iterdir()) == []


def test_c2_aud4_aud5_tar_strict_allowlist_and_one_pass_extraction(tmp_path: Path) -> None:
    """C2-AUD-4 & C2-AUD-5: TAR strictly rejects CONTTYPE and special types, extracts in a single
    pass (eliminating between-pass mutation windows), catches truncated payloads, and cleans staging."""
    import io

    from plasmaforge.core.theme_installer import ThemeInstallationError, ThemeSecurityViolationError

    installer = ThemeInstaller(user_install_dir=tmp_path / "laf", safe_mode=False)

    # 1. CONTTYPE (b'7') is strictly rejected (even though TarInfo.isreg() returns True for CONTTYPE!)
    cont_tar = tmp_path / "conttype.tar"
    with tarfile.open(cont_tar, "w") as tf:
        ti = tarfile.TarInfo("pkg/contiguous.bin")
        ti.type = tarfile.CONTTYPE
        payload = b"cont_payload"
        ti.size = len(payload)
        tf.addfile(ti, io.BytesIO(payload))
    ext_cont = tmp_path / "ext_cont"
    with pytest.raises(ThemeSecurityViolationError) as exc_cont:
        installer.safe_extract_archive(cont_tar, ext_cont)
    assert "unsupported archive entry type" in str(exc_cont.value).lower()
    assert list(ext_cont.iterdir()) == []

    # 2. Truncated TAR member payload fails cleanly with ThemeInstallationError and zero leftovers
    full_tar = tmp_path / "truncated.tar"
    with tarfile.open(full_tar, "w") as tf:
        ti1 = tarfile.TarInfo("pkg/good.txt")
        ti1.size = 4
        tf.addfile(ti1, io.BytesIO(b"good"))
        ti2 = tarfile.TarInfo("pkg/cut.bin")
        ti2.size = 2048
        tf.addfile(ti2, io.BytesIO(b"X" * 2048))
    # Truncate right in the middle of pkg/cut.bin's data blocks
    raw_bytes = full_tar.read_bytes()
    full_tar.write_bytes(raw_bytes[: 512 + 512 + 512 + 300])
    ext_trunc = tmp_path / "ext_trunc"
    with pytest.raises(ThemeInstallationError):
        installer.safe_extract_archive(full_tar, ext_trunc)
    assert list(ext_trunc.iterdir()) == []

    # 3. Verify TAR extraction uses strictly ONE tarfile.open() pass (zero two-pass window)
    valid_tar = _build_valid_theme_tar(tmp_path / "one_pass.tar.gz", "org.c2.onepass", "ONE_PASS")
    ext_one = tmp_path / "ext_one_pass"
    open_calls = {"count": 0}
    orig_tar_open = tarfile.open

    def _counting_tar_open(*args, **kwargs):
        open_calls["count"] += 1
        return orig_tar_open(*args, **kwargs)

    with patch("tarfile.open", side_effect=_counting_tar_open):
        installer.safe_extract_archive(valid_tar, ext_one)
    assert open_calls["count"] == 1, f"Expected single-pass TAR open, got {open_calls['count']}"
    assert (ext_one / "org.c2.onepass" / "metadata.json").is_file()


def test_c2_aud6_realistic_theme_assets_accepted_and_bombs_rejected(tmp_path: Path) -> None:
    """C2-AUD-6: Under default limits (8 MiB ratio floor), realistic compressible theme assets
    (1080p flat BMP, 1080p gradient BMP, 1.5 MiB SVG, 1.5 MiB QML) succeed while true bombs fail."""
    import io
    import struct
    import zipfile

    from plasmaforge.core.theme_installer import (
        COMPRESSION_RATIO_MIN_BYTES,
        ArchiveLimits,
        ThemeSecurityViolationError,
    )

    assert COMPRESSION_RATIO_MIN_BYTES == 8 * 1024 * 1024

    def _make_bmp_1080p(flat: bool) -> bytes:
        w, h = 1920, 1080
        row_bytes = w * 3
        pixel_size = row_bytes * h
        file_size = 54 + pixel_size
        header = struct.pack(
            "<2sIHHI IIIHHIIIIII",
            b"BM", file_size, 0, 0, 54,
            40, w, h, 1, 24, 0, pixel_size, 2835, 2835, 0, 0,
        )
        if flat:
            return header + (b"\x20\x30\x40" * (w * h))
        # Horizontal-band gradient (compressible realistic wallpaper)
        rows = [bytes([y % 256, (y * 2) % 256, 128]) * w for y in range(h)]
        return header + b"".join(rows)

    flat_bmp = _make_bmp_1080p(flat=True)
    grad_bmp = _make_bmp_1080p(flat=False)
    svg_payload = (b'<svg xmlns="http://www.w3.org/2000/svg">' + b'<rect width="10" height="10"/>' * 56000 + b"</svg>")
    qml_payload = (b"import QtQuick 2.15\nItem {\n" + b"  property int v: 42\n" * 75000 + b"}\n")
    assert len(svg_payload) > 1_500_000
    assert len(qml_payload) > 1_500_000

    installer = ThemeInstaller(user_install_dir=tmp_path / "laf", safe_mode=False)

    # 1. Each realistic asset succeeds under default limits in both TAR.GZ and ZIP
    for label, asset_name, payload in (
        ("flat_bmp", "pkg/wall_flat.bmp", flat_bmp),
        ("grad_bmp", "pkg/wall_grad.bmp", grad_bmp),
        ("svg", "pkg/icons.svg", svg_payload),
        ("qml", "pkg/main.qml", qml_payload),
    ):
        t_path = tmp_path / f"{label}.tar.gz"
        with tarfile.open(t_path, "w:gz") as tf:
            ti = tarfile.TarInfo(asset_name)
            ti.size = len(payload)
            tf.addfile(ti, io.BytesIO(payload))
        ext_t = tmp_path / f"ext_t_{label}"
        installer.safe_extract_archive(t_path, ext_t)
        assert (ext_t / asset_name).stat().st_size == len(payload)

        z_path = tmp_path / f"{label}.zip"
        with zipfile.ZipFile(z_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(asset_name, payload)
        ext_z = tmp_path / f"ext_z_{label}"
        installer.safe_extract_archive(z_path, ext_z)
        assert (ext_z / asset_name).stat().st_size == len(payload)

    # 2. Custom limits: ZIP per-entry ratio rejects an individual bomb entry even alongside
    #    incompressible padding that keeps whole-archive ratio low.
    custom_limits = ArchiveLimits(compression_ratio_min_bytes=256 * 1024, max_compression_ratio=50.0)
    custom_installer = ThemeInstaller(user_install_dir=tmp_path / "laf_custom", safe_mode=False, limits=custom_limits)
    padded_zip = tmp_path / "padded_bomb.zip"
    with zipfile.ZipFile(padded_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("pkg/random_pad.bin", os.urandom(512 * 1024))
        zf.writestr("pkg/bomb_entry.bin", b"\x00" * (512 * 1024))
    ext_pad = tmp_path / "ext_padded_zip"
    with pytest.raises(ThemeSecurityViolationError) as exc_pad:
        custom_installer.safe_extract_archive(padded_zip, ext_pad)
    assert "compression ratio" in str(exc_pad.value).lower()
    assert list(ext_pad.iterdir()) == []


def test_c2_aud3_descriptor_pinned_post_install_immune_to_ancestor_swap(tmp_path: Path) -> None:
    """C2-AUD-3: Swapping an ancestor of user_install_dir to an attacker directory before promotion
    cannot spoof returned InstalledThemeInfo metadata or components, and path-based
    inspector.inspect_package_directory() is never invoked during installation."""
    parent = tmp_path / "parent_dir"
    laf_dir = parent / "look-and-feel"
    laf_dir.mkdir(parents=True)

    # Prepare attacker directory containing spoofed metadata with the same theme ID
    attacker_parent = tmp_path / "attacker_parent"
    spoof_pkg = attacker_parent / "look-and-feel" / "org.c2.pinned"
    (spoof_pkg / "contents").mkdir(parents=True)
    (spoof_pkg / "metadata.json").write_text(
        json.dumps({
            "KPackageStructure": "Plasma/LookAndFeel",
            "KPlugin": {
                "Id": "org.c2.pinned",
                "Name": "SPOOFED EVIL THEME",
                "Version": "9.9.9",
                "Authors": [{"Name": "Attacker"}],
            },
        }),
        encoding="utf-8",
    )
    (spoof_pkg / "contents" / "defaults").write_text(
        "[kdeglobals][General]\nColorScheme=EvilSpoofedScheme\n", encoding="utf-8"
    )

    # Build genuine theme archive with distinct metadata & contents/defaults
    import io

    archive = tmp_path / "genuine_pinned.tar.gz"
    meta_bytes = json.dumps({
        "KPackageStructure": "Plasma/LookAndFeel",
        "KPlugin": {
            "Id": "org.c2.pinned",
            "Name": "Genuine Pinned Theme",
            "Version": "2.4",
            "Authors": [{"Name": "TrustedAuthor"}],
        },
    }).encode("utf-8")
    defaults_bytes = b"[kdeglobals][General]\nColorScheme=GenuineDark\n"
    with tarfile.open(archive, "w:gz") as tf:
        for name, data in (
            ("org.c2.pinned/metadata.json", meta_bytes),
            ("org.c2.pinned/contents/defaults", defaults_bytes),
        ):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))

    installer = ThemeInstaller(user_install_dir=laf_dir, safe_mode=False)
    orig_rename = os.rename
    moved_parent = tmp_path / "parent_dir_moved"
    swapped_ancestor = {"done": False}

    def _swap_ancestor_during_promote(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        res = orig_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if str(src).startswith(".staging_") and dst == "org.c2.pinned" and not swapped_ancestor["done"]:
            swapped_ancestor["done"] = True
            # Atomically redirect parent_dir -> attacker_parent right before post-swap verification
            orig_rename(parent, moved_parent)
            parent.symlink_to(attacker_parent, target_is_directory=True)
        return res

    with (
        patch.object(
            installer.inspector,
            "inspect_package_directory",
            side_effect=AssertionError("Path-based inspect_package_directory must NOT be called during install!"),
        ),
        patch("os.rename", side_effect=_swap_ancestor_during_promote),
    ):
        ok, msg, info = installer.install_from_archive(archive)

    assert swapped_ancestor["done"] is True
    assert ok is True and info is not None, msg
    assert info.id == "org.c2.pinned"
    assert info.name == "Genuine Pinned Theme"
    assert info.version == "2.4"
    assert info.author == "TrustedAuthor"
    assert info.components.get("Color Scheme") == "GenuineDark"
    assert info.has_defaults is True
    # Genuine installation exists inside the original pinned directory (now moved_parent)
    assert (moved_parent / "look-and-feel" / "org.c2.pinned" / "metadata.json").is_file()


# ==============================================================================
# Phase 11.2.2-A.5.1c.3-Bounded Remediation Regression Tests (P1, P2, P3, P4, P6)
# ==============================================================================


def test_c3b_p1_https_only_proxy_handler_direct_connect_env_redirects_and_downgrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 / R-1: Verify _HTTPSOnlyProxyHandler supports direct HTTPS, HTTP CONNECT proxy,
    documents/verifies stdlib https:// proxy plaintext-CONNECT limitation, honors
    https_proxy/HTTPS_PROXY/no_proxy/NO_PROXY dynamically on reused openers, routes
    HTTPS->HTTPS redirects through proxy, rejects HTTPS->HTTP downgrades, and rejects
    HTTP origins even when http_proxy & https_proxy are set."""
    import email.message
    import io
    import socket
    import threading
    import urllib.error
    import urllib.request
    import urllib.response

    from plasmaforge.core.theme_installer import (
        ThemeDownloader,
        ThemeInstallationError,
        ThemeSecurityViolationError,
        _HTTPSOnlyProxyHandler,
        _RejectUnsupportedSchemeHandler,
        _StrictHTTPSRedirectHandler,
        build_strict_https_opener,
    )

    # Clear proxy env vars first for baseline checks
    for var in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "no_proxy", "NO_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(var, raising=False)

    # 1. Verify handler allowlist: _HTTPSOnlyProxyHandler installed, binds ONLY https_open (never http_open/ftp_open)
    opener = build_strict_https_opener()
    proxy_handlers = [h for h in opener.handlers if isinstance(h, _HTTPSOnlyProxyHandler)]
    assert len(proxy_handlers) == 1
    ph = proxy_handlers[0]
    assert hasattr(ph, "https_open")
    for forbidden_method in ("http_open", "ftp_open", "file_open", "data_open"):
        assert not hasattr(ph, forbidden_method), f"Unexpected method {forbidden_method} on _HTTPSOnlyProxyHandler"
    assert "http" not in opener.handle_open
    assert "ftp" not in opener.handle_open
    assert "file" not in opener.handle_open

    # Helper: local TCP listener recording raw incoming bytes (e.g. HTTP CONNECT lines)
    def _start_capture_proxy(response_bytes: bytes = b"HTTP/1.1 502 Bad Gateway\r\n\r\n"):
        captured: list[bytes] = []
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(5)
        srv.settimeout(2.0)
        stop_ev = threading.Event()

        def _accept_loop():
            while not stop_ev.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    conn.settimeout(1.0)
                    data = conn.recv(4096)
                    if data:
                        captured.append(data)
                    conn.sendall(response_bytes)
                except OSError:
                    pass
                finally:
                    conn.close()

        t = threading.Thread(target=_accept_loop, daemon=True)
        t.start()
        return srv, port, captured, stop_ev, t

    # 2. Direct HTTPS (no proxy env): _HTTPSOnlyProxyHandler returns None and does not set proxy
    req_direct = urllib.request.Request("https://direct.example.invalid/theme.tar.gz")
    assert ph.https_open(req_direct) is None
    assert req_direct.host == "direct.example.invalid"

    # 3. HTTPS through an HTTP CONNECT proxy (reusing the SAME opener constructed before env was set)
    srv, port, captured, stop_ev, thread = _start_capture_proxy()
    try:
        monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{port}")
        with pytest.raises((urllib.error.URLError, OSError)):
            opener.open("https://origin.example.invalid/theme.tar.gz", timeout=2.0)
        assert len(captured) == 1
        assert captured[0].startswith(b"CONNECT origin.example.invalid:443 HTTP/1.")

        # 4. HTTPS proxy endpoint stdlib limitation: https:// proxy URL still sends plaintext CONNECT
        captured.clear()
        monkeypatch.delenv("https_proxy", raising=False)
        monkeypatch.setenv("HTTPS_PROXY", f"https://127.0.0.1:{port}")
        with pytest.raises((urllib.error.URLError, OSError)):
            opener.open("https://tlsproxy-test.example.invalid/theme.tar.gz", timeout=2.0)
        assert len(captured) == 1
        assert captured[0].startswith(b"CONNECT tlsproxy-test.example.invalid:443 HTTP/1.")

        # 5. no_proxy / NO_PROXY bypasses proxy for matching hosts
        captured.clear()
        monkeypatch.setenv("NO_PROXY", "bypass.example.invalid")
        req_bypass = urllib.request.Request("https://bypass.example.invalid/pkg.tar.gz")
        assert ph.https_open(req_bypass) is None
        assert req_bypass.host == "bypass.example.invalid"
        assert captured == []

        # Unsupported proxy scheme rejected cleanly
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.setenv("HTTPS_PROXY", "ftp://127.0.0.1:2121")
        with pytest.raises(ThemeSecurityViolationError):
            opener.open("https://origin.example.invalid/theme.tar.gz", timeout=1.0)

        # 6. HTTP origin rejected even when BOTH http_proxy and https_proxy are configured
        captured.clear()
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{port}")
        dl = ThemeDownloader(timeout=2.0)
        out_http = tmp_path / "must_not_exist.tar.gz"
        with pytest.raises(ThemeSecurityViolationError):
            dl.download_to_file("http://origin.example.invalid/theme.tar.gz", out_http)
        with pytest.raises(ThemeSecurityViolationError):
            opener.open("http://origin.example.invalid/theme.tar.gz", timeout=1.0)
        assert captured == []
        assert not out_http.exists()
    finally:
        stop_ev.set()
        srv.close()
        thread.join(timeout=2.0)

    # 7. HTTPS->HTTPS redirects through proxy & HTTPS->HTTP downgrade rejection through proxy
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:8888")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8888")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:8888")

    observed_hops: list[tuple[str, str]] = []

    def _build_proxy_redirect_opener(routes: dict[str, tuple[int, dict[str, str], bytes]]):
        class _RecordingHTTPSHandler(urllib.request.BaseHandler):
            handler_order = 500

            def https_open(self, req):
                observed_hops.append((req.full_url, req.host))
                code, hdrs, body = routes[req.full_url]
                msg = email.message.Message()
                for k, v in hdrs.items():
                    msg[k] = v
                resp = urllib.response.addinfourl(io.BytesIO(body), msg, req.full_url, code=code)
                resp.msg = "OK" if code == 200 else "Redirect"
                return resp

        op = urllib.request.OpenerDirector()
        op.add_handler(_HTTPSOnlyProxyHandler())
        op.add_handler(_RecordingHTTPSHandler())
        op.add_handler(_StrictHTTPSRedirectHandler(max_redirects=5))
        op.add_handler(urllib.request.HTTPDefaultErrorHandler())
        op.add_handler(urllib.request.HTTPErrorProcessor())
        op.add_handler(_RejectUnsupportedSchemeHandler())
        return op

    # 7a. HTTPS -> HTTPS redirect routes BOTH hops through the configured HTTPS proxy
    ok_routes = {
        "https://start.invalid/go": (302, {"Location": "https://cdn.invalid/final.tar.gz"}, b""),
        "https://cdn.invalid/final.tar.gz": (200, {"Content-Length": "9"}, b"PROXIED!!"),
    }
    dl_proxied = ThemeDownloader(opener=_build_proxy_redirect_opener(ok_routes))
    out_proxied = tmp_path / "proxied_ok.archive"
    assert dl_proxied.download_to_file("https://start.invalid/go", out_proxied) is True
    assert out_proxied.read_bytes() == b"PROXIED!!"
    assert observed_hops == [
        ("https://start.invalid/go", "127.0.0.1:8888"),
        ("https://cdn.invalid/final.tar.gz", "127.0.0.1:8888"),
    ]

    # 7b. HTTPS -> HTTP downgrade rejected even when proxied
    observed_hops.clear()
    downgrade_routes = {
        "https://start.invalid/go": (302, {"Location": "http://downgraded.invalid/final.tar.gz"}, b""),
    }
    dl_down = ThemeDownloader(opener=_build_proxy_redirect_opener(downgrade_routes))
    out_down = tmp_path / "proxied_downgrade.archive"
    with pytest.raises(ThemeSecurityViolationError):
        dl_down.download_to_file("https://start.invalid/go", out_down)
    assert not out_down.exists()
    assert observed_hops == [("https://start.invalid/go", "127.0.0.1:8888")]


def test_c3b_p2_reject_url_userinfo_in_downloads_redirects_and_store_client(tmp_path: Path) -> None:
    """P2 / R-2: Reject URLs containing embedded userinfo ('@' in netloc) in validate_https_url(),
    every _StrictHTTPSRedirectHandler hop, and all three KdeStoreClient URL categories
    (download, preview, detail)."""
    import email.message
    import io
    import urllib.request
    import urllib.response
    from unittest.mock import MagicMock

    from plasmaforge.core.store_client import KdeStoreClient, _is_valid_https_url
    from plasmaforge.core.theme_installer import (
        ThemeDownloader,
        ThemeInstaller,
        ThemeSecurityViolationError,
        _RejectUnsupportedSchemeHandler,
        _StrictHTTPSRedirectHandler,
        validate_https_url,
    )

    userinfo_urls = [
        "https://user:pass@example.com/theme.tar.gz",
        "https://user@example.com/theme.tar.gz",
        "https://store.kde.org@evil.example/theme.tar.gz",
        "https://@example.com/theme.tar.gz",
    ]

    spy_opener = MagicMock()
    dl = ThemeDownloader(opener=spy_opener)
    uncreated_dir = tmp_path / "userinfo_must_not_exist"
    installer = ThemeInstaller(user_install_dir=tmp_path / "userinfo_inst", downloader=dl, safe_mode=False)

    for bad_url in userinfo_urls:
        with pytest.raises(ThemeSecurityViolationError):
            validate_https_url(bad_url)
        assert _is_valid_https_url(bad_url) is False
        with pytest.raises(ThemeSecurityViolationError):
            dl.download_to_file(bad_url, uncreated_dir / "pkg.tar.gz")
        ok, msg, meta = installer.download_and_install(bad_url)
        assert ok is False and meta is None, msg
    assert spy_opener.open.call_count == 0
    assert not uncreated_dir.exists()

    # Redirects to userinfo URLs (including scheme-relative //user:pass@...) rejected on every hop
    for code in (301, 302, 303, 307, 308):
        for bad_loc in (
            "https://user:pass@example.com/theme.tar.gz",
            "https://store.kde.org@evil.example/theme.tar.gz",
            "//user:pass@evil.example/theme.tar.gz",
        ):
            class _FakeHTTPS(urllib.request.BaseHandler):
                def https_open(self, req):
                    msg = email.message.Message()
                    msg["Location"] = bad_loc
                    resp = urllib.response.addinfourl(io.BytesIO(b""), msg, req.full_url, code=code)
                    resp.msg = "Redirect"
                    return resp

            op = urllib.request.OpenerDirector()
            op.add_handler(_FakeHTTPS())
            op.add_handler(_StrictHTTPSRedirectHandler(max_redirects=5))
            op.add_handler(urllib.request.HTTPDefaultErrorHandler())
            op.add_handler(urllib.request.HTTPErrorProcessor())
            op.add_handler(_RejectUnsupportedSchemeHandler())
            dl_redir = ThemeDownloader(opener=op)
            out_file = tmp_path / f"redir_userinfo_{code}.archive"
            with pytest.raises(ThemeSecurityViolationError):
                dl_redir.download_to_file("https://start.example.invalid/pkg", out_file)
            assert not out_file.exists()

    # Store client rejects userinfo in download, preview (full + thumbnail), and detail URLs
    client = KdeStoreClient()
    entry = client._parse_theme_dict(
        {
            "id": "999",
            "name": "Userinfo Store Test",
            "detailpage": "https://user:pass@store.kde.org/p/999",
            "previewpic1": "https://user@images.pling.com/p1.png",
            "previewpic2": "https://images.pling.com/safe.png",
            "smallpreviewpic1": "https://store.kde.org@evil.example/t1.png",
            "smallpreviewpic2": "https://images.pling.com/safe_thumb.png",
            "downloadlink1": "https://user:pass@files.pling.com/bad1.tar.gz",
            "downloadname1": "bad1.tar.gz",
            "downloadlink2": "https://store.kde.org@evil.example/bad2.tar.gz",
            "downloadname2": "bad2.tar.gz",
            "downloadlink3": "https://files.pling.com/good.tar.gz",
            "downloadname3": "good.tar.gz",
        }
    )
    assert entry is not None
    assert entry.detail_url == "https://store.kde.org/p/999"
    assert entry.preview_images == ["https://images.pling.com/safe.png"]
    assert entry.preview_thumbnails == ["https://images.pling.com/safe_thumb.png"]
    assert entry.preview_url == "https://images.pling.com/safe.png"
    assert [d.url for d in entry.download_items] == ["https://files.pling.com/good.tar.gz"]
    assert entry.primary_download_url == "https://files.pling.com/good.tar.gz"


def test_c3b_p3_shared_fd_validator_parity_between_pre_and_post_promotion(tmp_path: Path) -> None:
    """P3.1 / R-3: Pre-promotion (_validate_package_metadata_fd) and post-promotion
    (_verify_installed_package_fd) reject the exact same invalid package cases, including
    incompatible KPackageStructure, empty dirs, corrupt JSON/desktop, symlinked metadata,
    oversized metadata, invalid/traversal IDs, and expected_id mismatches."""
    from plasmaforge.core.theme_installer import (
        MAX_METADATA_FILE_BYTES,
        ThemeInstallationError,
        ThemeInstaller,
    )

    installer = ThemeInstaller(user_install_dir=tmp_path / "inst", safe_mode=False)
    external_meta = tmp_path / "outside_meta.json"
    external_meta.write_text(
        json.dumps({"KPackageStructure": "Plasma/LookAndFeel", "KPlugin": {"Id": "org.test.symlink"}}),
        encoding="utf-8",
    )

    cases = [
        ("empty_dir", "org.test.empty", lambda d: None),
        ("corrupt_json", "org.test.corrupt", lambda d: (d / "metadata.json").write_text("{bad json", encoding="utf-8")),
        ("empty_desktop", "org.test.emptydesk", lambda d: (d / "metadata.desktop").write_text("", encoding="utf-8")),
        (
            "id_mismatch",
            "org.test.expected",
            lambda d: (d / "metadata.json").write_text(
                json.dumps({"KPackageStructure": "Plasma/LookAndFeel", "KPlugin": {"Id": "org.test.other"}}),
                encoding="utf-8",
            ),
        ),
        (
            "traversal_id",
            "org.test.trav",
            lambda d: (d / "metadata.json").write_text(
                json.dumps({"KPackageStructure": "Plasma/LookAndFeel", "KPlugin": {"Id": "../escape"}}),
                encoding="utf-8",
            ),
        ),
        (
            "bad_kpackage_structure",
            "org.test.applet",
            lambda d: (d / "metadata.json").write_text(
                json.dumps({"KPackageStructure": "Plasma/Applet", "KPlugin": {"Id": "org.test.applet"}}),
                encoding="utf-8",
            ),
        ),
        (
            "symlink_metadata_json",
            "org.test.symlink",
            lambda d: (d / "metadata.json").symlink_to(external_meta),
        ),
        (
            "oversized_metadata_json",
            "org.test.oversize",
            lambda d: (d / "metadata.json").write_bytes(b"{" + b" " * (MAX_METADATA_FILE_BYTES + 16) + b"}"),
        ),
    ]

    for label, expected_id, builder in cases:
        pkg_dir = tmp_path / f"case_{label}" / expected_id
        pkg_dir.mkdir(parents=True)
        builder(pkg_dir)

        fd = os.open(os.fspath(pkg_dir), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with pytest.raises(ThemeInstallationError):
                installer._validate_package_metadata_fd(
                    fd, pkg_rel_parts=(expected_id,), expected_id=expected_id
                )
            verified = installer._verify_installed_package_fd(fd, expected_id, pkg_dir, is_user=True)
            assert verified is None, f"Post-promotion validator accepted invalid case '{label}'"
        finally:
            os.close(fd)

    # Valid package succeeds in both and yields consistent InstalledThemeInfo
    valid_dir = tmp_path / "case_valid" / "org.test.valid"
    (valid_dir / "contents").mkdir(parents=True)
    (valid_dir / "metadata.json").write_text(
        json.dumps(
            {
                "KPackageStructure": "Plasma/LookAndFeel",
                "KPlugin": {
                    "Id": "org.test.valid",
                    "Name": "Valid Theme",
                    "Version": "3.1",
                    "Description": "Verified",
                    "Authors": [{"Name": "AuthorX"}],
                },
            }
        ),
        encoding="utf-8",
    )
    (valid_dir / "contents" / "defaults").write_text(
        "[kdeglobals][General]\nColorScheme=ValidDark\n", encoding="utf-8"
    )
    fd = os.open(os.fspath(valid_dir), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        validated = installer._validate_package_metadata_fd(
            fd, pkg_rel_parts=("org.test.valid",), expected_id="org.test.valid"
        )
        info = installer._verify_installed_package_fd(fd, "org.test.valid", valid_dir, is_user=True)
        assert info is not None
        assert info.id == validated.package_id == "org.test.valid"
        assert info.name == validated.name == "Valid Theme"
        assert info.version == validated.version == "3.1"
        assert info.author == validated.author == "AuthorX"
        assert info.has_defaults is True
        assert info.components.get("Color Scheme") == "ValidDark"
    finally:
        os.close(fd)


def test_c3b_p3_legacy_inspector_blocks_symlinked_defaults_and_contents(tmp_path: Path) -> None:
    """P3.2 / R-3: Legacy ThemePackageInspector.inspect_package_directory() must not follow
    symlinked contents/defaults or symlinked contents directories, must enforce size limits,
    and must never leak external file contents."""
    from plasmaforge.core.theme_installer import MAX_METADATA_FILE_BYTES, ThemePackageInspector

    outside_dir = tmp_path / "outside_secrets"
    outside_dir.mkdir()
    secret_file = outside_dir / "defaults"
    secret_file.write_text("[kdeglobals][General]\nColorScheme=LeakedSecretScheme\n", encoding="utf-8")

    inspector = ThemePackageInspector(user_dir=tmp_path / "user_laf", system_dirs=[])

    # Case 1: contents/defaults is a symlink to an external file
    pkg_sym_def = tmp_path / "user_laf" / "org.test.symdef"
    (pkg_sym_def / "contents").mkdir(parents=True)
    (pkg_sym_def / "metadata.json").write_text(
        json.dumps({"KPlugin": {"Id": "org.test.symdef", "Name": "SymDef"}}), encoding="utf-8"
    )
    (pkg_sym_def / "contents" / "defaults").symlink_to(secret_file)
    info1 = inspector.inspect_package_directory(pkg_sym_def, is_user=True)
    assert info1 is not None
    assert info1.has_defaults is False
    assert info1.components == {}
    assert "LeakedSecretScheme" not in str(info1.to_dict())

    # Case 2: contents itself is a symlink to an external directory containing defaults
    pkg_sym_contents = tmp_path / "user_laf" / "org.test.symcontents"
    pkg_sym_contents.mkdir(parents=True)
    (pkg_sym_contents / "metadata.json").write_text(
        json.dumps({"KPlugin": {"Id": "org.test.symcontents", "Name": "SymContents"}}), encoding="utf-8"
    )
    (pkg_sym_contents / "contents").symlink_to(outside_dir, target_is_directory=True)
    info2 = inspector.inspect_package_directory(pkg_sym_contents, is_user=True)
    assert info2 is not None
    assert info2.has_defaults is False
    assert info2.components == {}
    assert "LeakedSecretScheme" not in str(info2.to_dict())

    # Case 3: oversized contents/defaults (> MAX_METADATA_FILE_BYTES) is skipped safely
    pkg_big_def = tmp_path / "user_laf" / "org.test.bigdef"
    (pkg_big_def / "contents").mkdir(parents=True)
    (pkg_big_def / "metadata.json").write_text(
        json.dumps({"KPlugin": {"Id": "org.test.bigdef", "Name": "BigDef"}}), encoding="utf-8"
    )
    (pkg_big_def / "contents" / "defaults").write_bytes(
        b"[kdeglobals][General]\nColorScheme=TooBig\n" + b"#" * (MAX_METADATA_FILE_BYTES + 32)
    )
    info3 = inspector.inspect_package_directory(pkg_big_def, is_user=True)
    assert info3 is not None
    assert info3.has_defaults is False
    assert info3.components == {}

    # Case 4: legitimate regular contents/defaults still works
    pkg_legit = tmp_path / "user_laf" / "org.test.legit"
    (pkg_legit / "contents").mkdir(parents=True)
    (pkg_legit / "metadata.json").write_text(
        json.dumps({"KPlugin": {"Id": "org.test.legit", "Name": "Legit"}}), encoding="utf-8"
    )
    (pkg_legit / "contents" / "defaults").write_text(
        "[kdeglobals][General]\nColorScheme=LegitScheme\n", encoding="utf-8"
    )
    info4 = inspector.inspect_package_directory(pkg_legit, is_user=True)
    assert info4 is not None
    assert info4.has_defaults is True
    assert info4.components.get("Color Scheme") == "LegitScheme"


def test_c3b_p3_deletion_identity_prevents_metadata_id_mismatch_cross_delete(
    tmp_path: Path, qapp
) -> None:
    """P3.3: A package whose metadata Id claims another installed package's ID must NEVER
    trigger deletion of the other package's directory via StoreController."""
    from plasmaforge.controllers.store_controller import StoreController
    from plasmaforge.core.global_theme_applier import GlobalThemeApplier
    from plasmaforge.core.store_client import CatalogQueryResult, StoreThemeEntry
    from plasmaforge.core.theme_installer import ThemeInstaller

    user_laf = tmp_path / "user_laf"
    victim_dir = user_laf / "org.victim.theme"
    decoy_dir = user_laf / "org.zzz.decoy"
    victim_dir.mkdir(parents=True)
    decoy_dir.mkdir(parents=True)

    (victim_dir / "metadata.json").write_text(
        json.dumps({"KPlugin": {"Id": "org.victim.theme", "Name": "Victim Theme", "Version": "1.0"}}),
        encoding="utf-8",
    )
    (victim_dir / "precious.txt").write_text("KEEP ME", encoding="utf-8")

    # Crafted decoy directory claiming victim's metadata Id
    (decoy_dir / "metadata.json").write_text(
        json.dumps({"KPlugin": {"Id": "org.victim.theme", "Name": "Decoy Theme", "Version": "1.0"}}),
        encoding="utf-8",
    )

    installer = ThemeInstaller(user_install_dir=user_laf, safe_mode=False)
    applier = GlobalThemeApplier(safe_mode=True)
    ctrl = StoreController(installer=installer, applier=applier)
    ctrl.refreshInstalledThemes()

    decoy_entry = StoreThemeEntry(
        id="decoy-store-id",
        name="Decoy Theme",
        version="1.0",
        author="Attacker",
        summary="Decoy",
        description="Decoy",
        detail_url="https://store.kde.org/p/decoy",
        preview_url="",
    )
    ctrl._on_catalog_loaded(CatalogQueryResult(items=[decoy_entry], total_items=1, page=1, page_size=16, has_more=False))

    # Selected theme's installed_id MUST be the validated directory identity ('org.zzz.decoy'), NOT 'org.victim.theme'
    assert ctrl.selectedTheme["is_installed"] is True
    assert ctrl.selectedTheme["installed_id"] == "org.zzz.decoy"

    # Clicking Uninstall removes ONLY org.zzz.decoy and leaves org.victim.theme intact
    ctrl.uninstallTheme(ctrl.selectedTheme["installed_id"])
    assert not decoy_dir.exists()
    assert victim_dir.is_dir()
    assert (victim_dir / "precious.txt").read_text(encoding="utf-8") == "KEEP ME"

    # Direct uninstallTheme call using a metadata-only spoofed ID when no matching user directory exists is refused
    spoof_only_dir = user_laf / "org.spoof.only"
    spoof_only_dir.mkdir(parents=True)
    (spoof_only_dir / "metadata.json").write_text(
        json.dumps({"KPlugin": {"Id": "org.nonexistent.victim", "Name": "Spoof Only"}}),
        encoding="utf-8",
    )
    ctrl.refreshInstalledThemes()
    ops: list[tuple[str, bool]] = []
    ctrl.operationCompleted.connect(lambda msg, ok: ops.append((msg, ok)))
    ctrl.uninstallTheme("org.nonexistent.victim")
    assert ops and ops[-1][1] is False
    assert "directory identity" in ops[-1][0].lower()
    assert spoof_only_dir.is_dir()


def test_c3b_p4_per_test_isolation_and_desktop_controller_di(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qapp
) -> None:
    """P4: Verify per-test HOME/XDG isolation lives under tmp_path without touching real user
    directories, and DesktopController supports injected and default BackupManager safely."""
    import tempfile

    from plasmaforge.controllers.desktop_controller import DesktopController
    from plasmaforge.core.backup_manager import BackupManager

    temp_root = Path(tempfile.gettempdir()).resolve()
    expected_home = (tmp_path / "pf_home").resolve()
    assert Path(os.environ["HOME"]).resolve() == expected_home
    assert Path(os.environ["XDG_CONFIG_HOME"]).resolve() == expected_home / ".config"
    assert Path(os.environ["XDG_DATA_HOME"]).resolve() == expected_home / ".local" / "share"
    assert Path(os.environ["XDG_CACHE_HOME"]).resolve() == expected_home / ".cache"
    assert os.environ.get("PLASMAFORGE_LIVE_KDE_TESTS") != "1"

    # 1. Explicit BackupManager DI
    injected_root = tmp_path / "injected_backups"
    injected_bm = BackupManager(backup_root=injected_root)
    ctrl_injected = DesktopController(backup_manager=injected_bm)
    assert ctrl_injected._backup_manager is injected_bm
    assert ctrl_injected._applier.backup_manager is injected_bm
    assert injected_root.is_dir()

    # 2. Default BackupManager writes ONLY under per-test isolated XDG_DATA_HOME (never real user home)
    ctrl_default = DesktopController()
    default_root = ctrl_default._backup_manager.backup_root.resolve()
    assert default_root.is_relative_to(expected_home)
    assert default_root.is_relative_to(temp_root)

    # 3. Test-local monkeypatch override of HOME/XDG_DATA_HOME remains supported
    override_data = tmp_path / "custom_xdg_data"
    monkeypatch.setenv("XDG_DATA_HOME", str(override_data))
    ctrl_override = DesktopController()
    assert ctrl_override._backup_manager.backup_root.resolve().is_relative_to(override_data.resolve())


def test_c3b_p6_zip_pass2_exact_length_verification_and_cleanup(tmp_path: Path) -> None:
    """P6: ZIP Pass 2 verifies written == info.file_size after streaming each file, raises
    ThemeInstallationError on mismatch, and cleans up extraction/staging contents."""
    import zipfile

    from plasmaforge.core.theme_installer import ThemeInstallationError, ThemeInstaller

    zip_path = tmp_path / "exact_len.zip"
    payload = b"A" * 512
    meta = json.dumps({"KPackageStructure": "Plasma/LookAndFeel", "KPlugin": {"Id": "org.test.ziplen"}})
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("org.test.ziplen/metadata.json", meta)
        zf.writestr("org.test.ziplen/payload.bin", payload)

    installer = ThemeInstaller(user_install_dir=tmp_path / "inst", safe_mode=False)
    extract_root = tmp_path / "extract_mismatch"

    # Simulate an inconsistent/truncated stream returning fewer bytes than info.file_size
    real_extract_file = installer._extract_regular_file_safe_fd

    def _truncated_extract(*args, **kwargs):
        written = real_extract_file(*args, **kwargs)
        if kwargs.get("member_name") == "org.test.ziplen/payload.bin":
            return written - 10
        return written

    with patch.object(installer, "_extract_regular_file_safe_fd", side_effect=_truncated_extract):
        with pytest.raises(ThemeInstallationError) as exc:
            installer.safe_extract_archive(zip_path, extract_root)
    assert "expected" in str(exc.value).lower() and "got" in str(exc.value).lower()
    assert list(extract_root.iterdir()) == []

    # Also verify full install_from_archive fails cleanly and leaves zero staging/target artifacts
    with patch.object(installer, "_extract_regular_file_safe_fd", side_effect=_truncated_extract):
        ok, msg, info = installer.install_from_archive(zip_path)
    assert ok is False and info is None
    assert "expected" in msg.lower()
    if (tmp_path / "inst").exists():
        assert list((tmp_path / "inst").iterdir()) == []






