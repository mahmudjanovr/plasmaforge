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
    orig_rename = Path.rename

    # 1. Fail on target_dir.rename(backup_dir) -> original theme MUST remain untouched
    tdir = _seed_existing()

    def _fail_backup_rename(self: Path, target: Path):
        if self == tdir and target.name.startswith(".backup_"):
            raise OSError("simulated backup rename failure")
        return orig_rename(self, target)

    with patch.object(Path, "rename", _fail_backup_rename):
        ok, msg, meta = installer.install_from_archive(archive, force_overwrite=True)
    assert ok is False and meta is None
    assert (tdir / "sentinel.txt").read_text(encoding="utf-8") == "ORIGINAL_V1"

    # 2. Fail on staging_dir.rename(target_dir) -> original theme restored from backup
    tdir = _seed_existing()

    def _fail_swap_rename(self: Path, target: Path):
        if self.name.startswith(".staging_") and target == tdir:
            raise OSError("simulated swap failure")
        return orig_rename(self, target)

    with patch.object(Path, "rename", _fail_swap_rename):
        ok, msg, meta = installer.install_from_archive(archive, force_overwrite=True)
    assert ok is False and meta is None
    assert "automatically restored" in msg
    assert (tdir / "sentinel.txt").read_text(encoding="utf-8") == "ORIGINAL_V1"

    # 3. Fail on post-install verification -> partial v2 removed, original v1 restored
    tdir = _seed_existing()
    real_inspect = installer.inspector.inspect_package_directory

    def _fail_post_verify(path: Path, is_user: bool = True):
        if path == tdir:
            return None
        return real_inspect(path, is_user=is_user)

    with patch.object(installer.inspector, "inspect_package_directory", side_effect=_fail_post_verify):
        ok, msg, meta = installer.install_from_archive(archive, force_overwrite=True)
    assert ok is False and meta is None
    assert "automatically restored" in msg
    assert (tdir / "sentinel.txt").read_text(encoding="utf-8") == "ORIGINAL_V1"

    # 4. Fail on swap AND fail on backup_dir.rename(target_dir) -> surfaces ROLLBACK FAILED
    tdir = _seed_existing()

    def _fail_swap_and_restore(self: Path, target: Path):
        if self.name.startswith(".staging_") and target == tdir:
            raise OSError("swap boom")
        if self.name.startswith(".backup_") and target == tdir:
            raise OSError("restore boom")
        return orig_rename(self, target)

    with patch.object(Path, "rename", _fail_swap_and_restore):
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
