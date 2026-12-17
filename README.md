# PlasmaForge

> **Native Linux desktop customization studio for KDE Plasma 6 on Wayland.**

PlasmaForge is a dark-first desktop customization studio engineered for Linux systems running KDE Plasma 6 on Wayland (with Arch Linux as the primary target). Built with Python, PySide6, and Qt Quick / QML, it provides a safe, responsive workspace optimized for integrated graphics and 8 GB RAM laptops.

---

## Architecture & Project Structure

PlasmaForge maintains a strict separation between Qt Quick presentation, QML controller singletons, and transactional system safety boundaries:

```
plasmaforge/
├── run.py                                  # Entrypoint launcher (--diagnostics, --safe-mode, --offscreen, --version, --help)
├── pyproject.toml                          # Project metadata and pytest configuration
├── plasmaforge/
│   ├── __init__.py
│   ├── main.py                             # Application bootstrap & QML singleton registration
│   ├── core/                               # Core system logic & transactional safety boundaries
│   │   ├── config.py                       # XDG-compliant app configuration (~/.config/plasmaforge)
│   │   ├── system_info.py                  # Read-only detection of KDE Plasma 6 and host environment
│   │   ├── adapter_boundary.py             # Safe configuration change contract & DryRunAdapter
│   │   ├── backup_manager.py               # Cryptographic snapshots (SHA256 manifests & restore)
│   │   ├── transaction.py                  # Reusable 6-stage TransactionalSafetyEngine & rollback
│   │   ├── themes.py                       # Installed color scheme & Plasma style discovery
│   │   ├── theme_presets.py                # Reactive Theme Studio draft presets & persistence
│   │   ├── color_scheme_applier.py         # Safe/Live KDE color scheme applier with rollback
│   │   ├── store_client.py                 # Live KDE Store OCS API client (api.kde-look.org)
│   │   ├── theme_installer.py              # Archive validation, permission sanitization & atomic install
│   │   ├── global_theme_applier.py         # Global Theme impact/dependency analyzer & safe applier
│   │   ├── desktop_inspector.py            # Live KDE Plasma 6 containment/panel/widget inspection
│   │   ├── desktop_layout.py               # Desktop layout models, detection & safe layout applier
│   │   ├── kde_panel_editor.py             # Live D-Bus panel property editing & verification
│   │   ├── kde_widget_placer.py            # Safe widget placement/removal via PlasmaShell scripting
│   │   ├── widget_catalog.py               # Discovery of installed Plasma 6 widgets
│   │   ├── layout_presets.py               # Curated & user-saved desktop layout presets
│   │   ├── profiles.py                     # Versioned Setup Gallery profile schema (v1) & JSON I/O
│   │   └── presets.py                      # Curated native desktop recipe catalog
│   ├── controllers/                        # QML presentation singletons (PlasmaForge.Controllers 1.0)
│   │   ├── app_controller.py               # Active view navigation, safe mode sync & status toasts
│   │   ├── system_controller.py            # Host & KDE Plasma 6 tool diagnostics
│   │   ├── theme_controller.py             # Reactive theme editor, presets & KDE palette applier
│   │   ├── store_controller.py             # Async KDE Store catalog, downloads, installs & apply modal
│   │   ├── desktop_controller.py           # Desktop Builder live inspection, drafts & widget catalog
│   │   ├── preset_controller.py            # Setup Gallery filtering, search & import/export
│   │   ├── backup_controller.py            # Snapshot creation, SHA256 verification, diff & restore
│   │   └── settings_controller.py          # Runtime preferences & Safe Mode / Live Mode toggle
│   └── qml/                                # Qt Quick presentation layer
│       ├── main.qml                        # Main window, adaptive sidebar shell & toast overlay
│       ├── theme/                          # Dark-first design tokens singleton (Theme.qml)
│       ├── components/                     # Reusable UI controls (PFButton, PFCard, PFBadge, etc.)
│       └── views/                          # 7 workspace views
│           ├── OverviewView.qml
│           ├── ThemeStudioView.qml         # Reactive theme editor + KDE system palettes & diff modal
│           ├── DesktopBuilderView.qml      # Display blueprint, live inspector, panels & widgets
│           ├── SetupGalleryView.qml        # Responsive profile cards, blueprints & JSON import/export
│           ├── GlobalThemesView.qml        # KDE Store browser, dependency warnings & apply modal
│           ├── BackupRestoreView.qml       # Snapshot manager, dry-run diff & transactional restore
│           └── SettingsView.qml            # Safe Mode / Live Mode & host diagnostics
└── tests/                                  # Automated pytest suite (21 test modules)
    ├── conftest.py                         # Shared session-wide offscreen QGuiApplication fixture
    ├── test_kde_plasma6_integration.py     # Isolated KDE 6 end-to-end & opt-in live session suite
    ├── test_e2e_desktop_validation.py      # Desktop customization & disposable panel validation
    ├── test_store_catalog.py               # OCS API JSON/XML parsing & error handling
    ├── test_theme_installer.py             # Archive security, permission sanitization & atomic rollback
    ├── test_global_theme_applier.py        # Global Theme apply, rollback & third-party dependency checks
    ├── test_store_controller.py            # StoreController async callbacks & confirmation state
    └── ...                                 # Core safety, backup, theme, desktop, profile & QML tests
```

---

## Transactional Safety Model

PlasmaForge enforces a strict safety boundary across all customization workflows:

1. **Allowlisted Configuration Targets**:
   - Only allowlisted KDE configuration files (`kdeglobals`, `plasmarc`, `plasma-org.kde.plasma.desktop-appletsrc`, `kwinrc`, `kglobalshortcutsrc`, `kcminputrc`) within the user's configuration root can be targeted. Path traversal and non-allowlisted paths are rejected before execution.
2. **Safe Mode by Default**:
   - Safe Mode is enabled by default. Dry-run simulations compute diffs and verify the snapshot subsystem without modifying live `~/.config` files and without requiring KDE desktop binaries to be installed on the host.
   - Simulated runs are always labeled as Safe Mode dry-runs and never reported as live desktop changes.
3. **Live Mode Verification & Automatic Rollback**:
   - Live Mode requires explicit user confirmation via an in-window modal and requires the real KDE utility (`plasma-apply-colorscheme`, `plasma-apply-lookandfeel`, etc.) to be present.
   - Before modifying live files, an automatic pre-apply snapshot is created and its SHA256 manifest is verified on disk.
   - Subprocesses execute exclusively with argument vectors (`shell=False`) and timeouts. `plasmashell` is never killed or restarted automatically.
   - If execution or post-apply verification fails, the engine automatically rolls back the affected configuration files to the pre-apply snapshot.
4. **Restore Safety Policy**:
   - Automatic rollback of a failed live transaction always runs immediately.
   - Manual restore actions (`restore_backup`, **Restore Previous Scheme**, **Restore Previous Layout**, and **Restore Snapshot**) never silently write KDE configuration files in Safe Mode; live restoration requires Live Mode, explicit confirmation, and creates an automatic pre-restore safety snapshot first.

---

## Recent Development Highlights (Phases 7–9)

### Phase 7 — UI/UX Audit & Stabilization
- Audited all 7 views, shared components, modals, empty states, and toast notifications via offscreen screenshots across `800×560`, `1100×720`, and `1440×900` window sizes.
- Fixed `PFButton` content alignment (wrapping inner content inside a centering container), icon-only sizing, and added a styled `"warning"` button variant.
- Resolved horizontal overflow and clipping in **Setup Gallery**, **Theme Studio** (restoring side-by-side Live Preview and wrapping confirmation modal diffs), **Global Themes** (wrapping toolbar, readable download counts, collapsible compact detail sidebar), **Backups & Restore**, **Settings**, and the compact sidebar header.
- Updated **Overview** with dynamic Safe/Live Mode status and a 2×2 Studio Modules grid including Global Themes.

### Phase 8 — Global Themes Store (OCS API & Safe Atomic Installation)
- **Live KDE Store OCS API Integration**: Queries `https://api.kde-look.org/ocs/v1` (with JSON and XML fallback parsing) for real Plasma Global Themes (`Look and Feel` packages), supporting search, Popular/Newest/Rating sorting, pagination, preview thumbnails, and direct links to `store.kde.org`.
- **Archive Validation & Permission Sanitization**:
  - Rejects absolute paths, `..` traversal, Zip Slip entries, symlink escapes outside the extraction root, and malformed/missing `metadata.json` or `metadata.desktop`.
  - Verifies MD5 checksums when provided by the catalog and cleans up partial files on cancellation or error.
  - Normalizes extracted file/directory permissions after extraction (repairing `0o000` archive modes and stripping `setuid`/`setgid`/`sticky` bits).
- **Atomic Installation & Rollback**:
  - Installs strictly into the per-user Look and Feel directory (`~/.local/share/plasma/look-and-feel/<package_id>`).
  - Stages packages into a hidden `.staging_*` directory, verifies metadata before swapping, backs up any existing installation to `.backup_*`, verifies the final target, and automatically restores the previous installation (or removes partial files) if any step fails.
- **Third-Party Dependency Transparency**:
  - Inspects `contents/defaults` across XDG data directories for referenced Color Schemes, Plasma Desktop Themes, Icon Themes, Cursor Themes, and KWin Window Decorations.
  - Clearly labels dependencies as **Required** vs. **Optional** and **Installed** vs. **Missing** in both the Detail Inspector sidebar and the scrollable Apply Confirmation modal.
  - Never silently installs external third-party icon or cursor packs; clearly documents KDE fallback behavior instead.

### Phase 9 — KDE Integration & Release Readiness
- Made `KdeColorSchemeApplier` Safe Mode dry-run simulation independent of `/usr/bin/plasma-apply-colorscheme` presence while preserving strict real-binary enforcement, verification, and rollback in Live Mode.
- Added [tests/test_kde_plasma6_integration.py](tests/test_kde_plasma6_integration.py) covering isolated end-to-end verification of all six KDE workflows (color schemes, Global Themes, desktop layouts, panel configuration, cryptographic backup/restore, and theme installation) plus read-only and opt-in (`PLASMAFORGE_LIVE_KDE_TESTS=1`) real Plasma 6 Wayland checks.

---

## Navigation Sections

1. **Overview**: Host system summary, active Look & Feel theme, Qt/Wayland status, dynamic Safe/Live Mode metrics, snapshot counter, Studio Modules launcher, and KDE 6 binary availability indicators.
2. **Theme Studio**: Reactive theme editor with live preview canvas and persistent JSON presets, plus KDE System Palettes inspector with unified `kdeglobals` diff preview, confirmation modal, and previous-scheme restore.
3. **Desktop Builder**: Interactive 16:9 display blueprint, live KDE Plasma 6 containment/panel inspector, panel/dock layout controls, installed widget catalog, and layout preset manager.
4. **Setup Gallery**: Schema-v1 validated desktop profiles with category/search filtering, safe staging to Theme Studio and Desktop Builder, and strict JSON import/export.
5. **Global Themes**: Live KDE Store OCS catalog browser, download progress & cancellation, safe per-user installation/uninstallation, required/optional dependency audit, and transactional `plasma-apply-lookandfeel` confirmation modal.
6. **Backups & Restore**: Cryptographic SHA256 snapshot creation, search filtering, integrity verification, dry-run diff comparison, and transactional restoration.
7. **Settings**: Dynamic Safe Mode / Live Mode toggle, snapshot storage directory, UI appearance/motion preferences, and environment diagnostics.

---

## Launch Instructions

### Prerequisites
- Linux (KDE Plasma 6 on Wayland recommended for live customization; Safe Mode previews and tests run headless on any Linux host)
- Python >= 3.11 with `PySide6>=6.6.0` and `pytest`

### Quick Start

```bash
# Run read-only KDE Plasma 6 environment diagnostics (works even without PySide6; zero desktop changes)
.venv/bin/python run.py --diagnostics

# Launch PlasmaForge (Safe Mode is enabled by default)
.venv/bin/python run.py

# Launch PlasmaForge forcing Safe Mode (overrides a previously saved Live Mode setting)
.venv/bin/python run.py --safe-mode

# Headless offscreen startup smoke test
.venv/bin/python run.py --offscreen

# Print version / CLI help
.venv/bin/python run.py --version
.venv/bin/python run.py --help
```

---

## Automated Test Suite & Real KDE Plasma 6 Validation

Run the full test suite in offscreen mode (automatically isolated to a temporary `HOME` and XDG directory tree; never touches `~/.config` or `~/.local/share`):

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/pytest -v
```

### Current Verification Status

In the headless Ubuntu 24.04 validation environment (without a running KDE Plasma 6 session):
- **Full pytest suite**: **182 passed, 4 skipped, 0 failed**
  - The 4 skipped tests are live KDE Plasma 6 D-Bus tests in `tests/test_e2e_desktop_validation.py` and `tests/test_kde_plasma6_integration.py` (disposable live panel mutation tests require `PLASMAFORGE_LIVE_KDE_TESTS=1` plus an active Plasma 6 D-Bus session; read-only probes require an active Plasma 6 D-Bus session).
- **Offscreen QML smoke test** (`run.py --offscreen`): **Passed**
- **Read-only diagnostics CLI** (`run.py --diagnostics`): **Passed**
- **Screenshot UI verification**: Verified all 7 views at `800×560` and `1100×720`, complex views at `1440×900`, empty states, toast notifications, and confirmation modals using Qt's offscreen software renderer.

### Validating on a Real KDE Plasma 6 Wayland Desktop

Follow the step-by-step non-destructive manual runbook in [docs/KDE_PLASMA6_VALIDATION.md](docs/KDE_PLASMA6_VALIDATION.md).

To run the opt-in live disposable panel edit round-trip on a real KDE Plasma 6 Wayland desktop (creates a temporary panel, edits and reverts it, then deletes it without touching existing user panels):

```bash
PLASMAFORGE_LIVE_KDE_TESTS=1 .venv/bin/pytest \
  tests/test_kde_plasma6_integration.py \
  tests/test_e2e_desktop_validation.py -v
```

---

## Known Limitations & Environment Boundaries

- **Real KDE Plasma 6 Session Verification**: Live execution of `plasma-apply-colorscheme`, `plasma-apply-lookandfeel`, and `qdbus6` `org.kde.PlasmaShell.evaluateScript` has been verified against isolated temporary configurations and subprocess test harnesses in this headless environment, **not** against a live interactive KDE Plasma 6 Wayland desktop session. End-to-end live session verification should be run on a real KDE Plasma 6 Wayland host before tagging a public release.
- **Third-Party Theme Assets**: Global Themes from `store.kde.org` often reference separate icon packs, cursor themes, or KWin decorations in `contents/defaults`. PlasmaForge detects and reports these missing optional dependencies clearly, but intentionally does not auto-download or silently install third-party asset packages.
- **Preview-Only Layout Attributes**: While panel edge position, thickness, visibility, and widget placement are backed by KDE configuration / D-Bus scripting, decorative dock padding and floating margin previews in Desktop Builder remain visual simulations.
- **Configuration Scope**: Transactional backup and rollback cover the 6 allowlisted KDE configuration files (`kdeglobals`, `plasmarc`, `plasma-org.kde.plasma.desktop-appletsrc`, `kwinrc`, `kglobalshortcutsrc`, `kcminputrc`) and cannot revert unrelated side effects made outside KDE configuration files.
