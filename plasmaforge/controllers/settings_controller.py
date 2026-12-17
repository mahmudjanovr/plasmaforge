"""Settings controller exposing user preferences and Phase 1 safety constraints."""

from __future__ import annotations

from PySide6.QtCore import Property, QObject, Signal, Slot

from plasmaforge.core.config import AppConfig, get_config, save_config


class SettingsController(QObject):
    """Coordinates application preferences and enforces Phase 1 safety restrictions."""

    settingsChanged = Signal()
    safeModeChanged = Signal()
    saveNotification = Signal(str, bool)
    liveModeConfirmDialogChanged = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._config: AppConfig = get_config()
        self._show_live_mode_confirm_dialog = False
        self._live_mode_readiness_issues: list[str] = []

    @Property(bool, notify=liveModeConfirmDialogChanged)
    def showLiveModeConfirmDialog(self) -> bool:
        return self._show_live_mode_confirm_dialog

    @Property(list, notify=liveModeConfirmDialogChanged)
    def liveModeReadinessIssues(self) -> list[str]:
        return list(self._live_mode_readiness_issues)

    @Slot()
    def requestEnableLiveMode(self) -> None:
        """Run read-only readiness preflight and open explicit confirmation dialog for Live Mode."""
        if not self._config.safe_mode:
            return
        from plasmaforge.core.system_info import check_live_mode_readiness

        ready, reasons = check_live_mode_readiness()
        self._live_mode_readiness_issues = reasons
        if not ready:
            self._show_live_mode_confirm_dialog = False
            self.liveModeConfirmDialogChanged.emit()
            self.saveNotification.emit(
                f"Cannot enable Live Mode: {'; '.join(reasons)}",
                False,
            )
            return

        self._show_live_mode_confirm_dialog = True
        self.liveModeConfirmDialogChanged.emit()

    @Slot(result=bool)
    def confirmEnableLiveMode(self) -> bool:
        """Explicitly confirm switching from Safe Mode to Live Mode after readiness passes."""
        if not self._show_live_mode_confirm_dialog:
            self.saveNotification.emit(
                "Explicit confirmation required: request Live Mode activation first.",
                False,
            )
            return False
        self._show_live_mode_confirm_dialog = False
        self.liveModeConfirmDialogChanged.emit()
        return self.setSafeMode(False, confirmed=True)

    @Slot()
    def cancelEnableLiveMode(self) -> None:
        """Cancel Live Mode activation confirmation dialog."""
        self._show_live_mode_confirm_dialog = False
        self.liveModeConfirmDialogChanged.emit()

    @Property(bool, notify=safeModeChanged)
    def safeMode(self) -> bool:
        return self._config.safe_mode

    @Slot(bool, result=bool)
    def setSafeMode(self, enabled: bool, confirmed: bool = False) -> bool:
        if enabled:
            changed = (self._config.safe_mode is not True) or (self._config.dry_run is not True)
            self._config.safe_mode = True
            self._config.dry_run = True
            if changed:
                save_config(self._config)
                self.safeModeChanged.emit()
                self.settingsChanged.emit()
                self.saveNotification.emit("Safe Mode activated (simulations only).", True)
            return True

        # Switching to Live Mode (enabled=False) requires explicit confirmation AND readiness
        if not confirmed:
            self.saveNotification.emit(
                "Explicit confirmation is required to disable Safe Mode and enable Live Mode.",
                False,
            )
            return False

        from plasmaforge.core.system_info import check_live_mode_readiness

        ready, reasons = check_live_mode_readiness()
        self._live_mode_readiness_issues = reasons
        if not ready:
            self.liveModeConfirmDialogChanged.emit()
            self.saveNotification.emit(
                f"Cannot enable Live Mode: {'; '.join(reasons)}",
                False,
            )
            return False

        self._config.safe_mode = False
        self._config.dry_run = False
        save_config(self._config)
        self.safeModeChanged.emit()
        self.settingsChanged.emit()
        self.saveNotification.emit(
            "Live Mode activated: desktop changes will be applied directly.",
            True,
        )
        return True

    @Property(bool, notify=settingsChanged)
    def dryRun(self) -> bool:
        return self._config.dry_run

    @Property(str, notify=settingsChanged)
    def backupDir(self) -> str:
        return self._config.backup_dir

    @Property(str, notify=settingsChanged)
    def themeMode(self) -> str:
        return self._config.theme_mode

    @Property(bool, notify=settingsChanged)
    def enableAnimations(self) -> bool:
        return self._config.enable_animations

    @Property(bool, notify=settingsChanged)
    def autoBackupOnPreview(self) -> bool:
        return self._config.auto_backup_on_preview

    @Slot(str)
    def setBackupDir(self, path: str) -> None:
        clean = path.strip()
        if clean and clean != self._config.backup_dir:
            self._config.backup_dir = clean
            save_config(self._config)
            self.settingsChanged.emit()
            self.saveNotification.emit("Backup directory updated.", True)

    @Slot(str)
    def setThemeMode(self, mode: str) -> None:
        if mode in {"dark", "light", "system"} and mode != self._config.theme_mode:
            self._config.theme_mode = mode
            save_config(self._config)
            self.settingsChanged.emit()
            self.saveNotification.emit("Theme preference updated.", True)

    @Slot(bool)
    def setEnableAnimations(self, enabled: bool) -> None:
        if enabled != self._config.enable_animations:
            self._config.enable_animations = enabled
            save_config(self._config)
            self.settingsChanged.emit()
            self.saveNotification.emit("Animation preference updated.", True)

    @Slot(bool)
    def setAutoBackupOnPreview(self, enabled: bool) -> None:
        if enabled != self._config.auto_backup_on_preview:
            self._config.auto_backup_on_preview = enabled
            save_config(self._config)
            self.settingsChanged.emit()
            self.saveNotification.emit("Auto-backup preference updated.", True)
