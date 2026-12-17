# PlasmaForge — Real KDE Plasma 6 Wayland Manual Validation Guide

This guide defines the safe, step-by-step validation workflow to run on a real **Arch Linux + KDE Plasma 6 (Wayland)** desktop before tagging a public release.

> **Safety Rule:** Never run Live Mode tests without first recording your baseline state and creating a verified SHA256 snapshot. PlasmaForge keeps **Safe Mode ON** by default and never kills or restarts `plasmashell` automatically.

---

## 0. Read-Only Preflight & Baseline Capture (Zero Mutations)

Run the built-in read-only diagnostics command first:

```bash
.venv/bin/python run.py --diagnostics
```

Confirm the output reports:
- `Session Protocol : wayland`
- `KDE Plasma Version : 6.x.y (Plasma 6 detected: yes)`
- `KDE Frameworks Version : 6.x.y`
- `PlasmaShell D-Bus : ready`
- All 7 utilities (`plasmashell`, `plasma-apply-colorscheme`, `plasma-apply-lookandfeel`, `kwriteconfig6`, `kreadconfig6`, `qdbus6`, `kf6-config`) marked `INSTALLED`
- `~/.config/kdeglobals`, `~/.config/plasmarc`, `~/.config/plasma-org.kde.plasma.desktop-appletsrc` marked `present`

Record your initial desktop state read-only:

```bash
kreadconfig6 --file kdeglobals --group General --key ColorScheme
kreadconfig6 --file kdeglobals --group KDE --key LookAndFeelPackage
plasma-apply-colorscheme -l
plasma-apply-lookandfeel -l
```

Run the standard automated test suite (runs strictly against isolated temp directories; does **not** touch `~/.config`):

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/pytest -v
.venv/bin/python run.py --offscreen
```

---

## 1. Create a Restorable Baseline Snapshot

Launch PlasmaForge in GUI mode:

```bash
.venv/bin/python run.py
```

1. Confirm the top bar badge reads **Safe Mode** and the sidebar footer reads **Safe Sandbox Active**.
2. Open **Backups & Restore**.
3. Enter description `Pre-Validation Baseline (Plasma 6 Wayland)` and click **Create Snapshot**.
4. Select the new snapshot and click **Verify Integrity**.
   - **Expected:** Green integrity confirmation confirming all SHA256 checksums match.
5. Note the snapshot ID (e.g. `snap_YYYYMMDD_HHMMSS`). Keep this ID for full recovery at any point.

---

## 2. Safe Mode Color Scheme Simulation

1. Confirm **Safe Mode** is ON in **Settings**.
2. Open **Theme Studio → KDE System Palettes**.
3. Select a color scheme different from your active scheme.
4. Click **Preview Changes (Diff)** and inspect the unified `~/.config/kdeglobals` diff.
5. Click **Apply Color Scheme** → review the confirmation modal → click **Confirm Simulation**.
6. **Expected:**
   - Toast clearly states `Safe Mode active: Simulated ... Live desktop session was not modified (snapshot: ...)`.
   - Running `kreadconfig6 --file kdeglobals --group General --key ColorScheme` still returns your original scheme.
   - Your desktop colors did **not** change.

---

## 3. Live Mode Color Scheme Application & Restore

1. Open **Settings** and toggle to **Live Mode** (confirm warning badge changes to amber **Live Mode**).
2. Open **Theme Studio → KDE System Palettes** and select an installed alternative scheme (e.g., `BreezeLight` if currently `BreezeDark`).
3. Click **Apply Color Scheme**, confirm the modal displays:
   - Live Session Update warning
   - Automatic pre-apply SHA256 backup notice
   - Exact unified diff for `~/.config/kdeglobals`
4. Click **Apply to KDE Session**.
5. **Expected:**
   - Toast reports `Successfully applied and verified ... (backup: snap_...)`.
   - Running KDE Plasma 6 windows update to the new color scheme without restarting `plasmashell`.
   - `kreadconfig6 --file kdeglobals --group General --key ColorScheme` matches the new scheme.
6. Click **Restore `<previous_scheme>`** in Theme Studio header.
7. **Expected:**
   - Original color scheme is restored cleanly and verified in `kdeglobals` and running apps.

---

## 4. Global Look-and-Feel Store: Install, Dependency Check, Apply & Uninstall

1. Keep **Safe Mode** ON initially (switch back in **Settings**).
2. Open **Global Themes**. Confirm live catalog items and preview thumbnails load from `api.kde-look.org`.
3. Pick a lightweight Plasma 6-compatible Global Theme and click **Download & Install**.
4. **Expected:**
   - Progress bar updates during download; archive is validated, permissions sanitized, and atomically installed into `~/.local/share/plasma/look-and-feel/<package_id>`.
   - Detail inspector displays **Dependencies & Compatibility** with **Required** vs. **Optional** and **Installed** vs. **Missing** badges.
   - Any missing icon/cursor theme shows an amber warning explicitly noting PlasmaForge does **not** auto-install third-party asset packs.
5. Click **Apply Global Theme** in Safe Mode → verify confirmation modal shows affected config files, dependency checklist, warnings, and diff → click **Simulate Apply (Safe Mode)**.
   - **Expected:** Simulation succeeds without modifying `~/.config/kdeglobals` or `~/.config/plasmarc`.
6. *(Optional Live Mode test)* Switch to **Live Mode**, click **Apply Global Theme** → **Confirm & Apply Live**.
   - **Expected:** Pre-apply backup created, `plasma-apply-lookandfeel -a <id>` runs, `LookAndFeelPackage` is verified in `~/.config/kdeglobals`, and desktop updates cleanly.
7. Restore your baseline snapshot in **Backups & Restore**, then click **Uninstall** on the test Global Theme.
   - **Expected:** Theme directory is removed from `~/.local/share/plasma/look-and-feel/` without affecting any other themes or `~/.config` files.

---

## 5. Backup & Restore Verification

1. Open **Backups & Restore**.
2. Select your `Pre-Validation Baseline` snapshot and click **Dry-Run Diff**.
   - **Expected:** Shows exact diff (or 0 modified files if already restored).
3. Click **Verify Integrity** → confirm SHA256 verification passes.
4. Click **Restore Snapshot** → confirm modal explains a pre-restore safety snapshot is created automatically → confirm restore.
5. **Expected:** Snapshot restores byte-for-byte with post-restore SHA256 verification.

### Restore Safety Policy
- **Automatic rollback** inside a failed live transaction always runs immediately to restore the pre-apply snapshot.
- **Manual restore operations** (`restore_backup`, **Restore Previous Scheme**, **Restore Previous Layout**, and **Restore Snapshot**) never silently modify KDE configuration files while **Safe Mode** is active.
- **Live restoration** requires **Live Mode** and explicit confirmation (`confirmed=True`). A pre-restore safety snapshot is created automatically before overwriting any KDE config file.
- If **Safe Mode** is re-enabled while a restore confirmation dialog is open, confirming cancels the restore without writing to disk.

---

## 6. Desktop Panel Inspection & Opt-In Live Disposable Panel Test

1. Open **Desktop Builder** and click **Refresh Inspection**.
2. **Expected:**
   - Status strip reports `Source: Live D-Bus` and lists your existing KDE Plasma 6 panel containments accurately without modifying them.
3. To validate real live panel editing, widget placement, verification, and cleanup **without touching any of your existing panels**, run the dedicated opt-in live test command:

```bash
PLASMAFORGE_LIVE_KDE_TESTS=1 .venv/bin/pytest \
  tests/test_kde_plasma6_integration.py \
  tests/test_e2e_desktop_validation.py -v
```

What this opt-in command does:
- Records your exact list of existing panel IDs before starting.
- Creates a brand-new disposable test panel via `org.kde.PlasmaShell.evaluateScript`.
- Edits panel properties (`location`, `height`, `hiding`), verifies them live, reverts them, places and removes `org.kde.plasma.panelspacer`, and deletes the disposable panel in a `finally:` block.
- Asserts your final panel IDs strictly equal your initial panel IDs.

---

## 7. Failed Operation Rollback Verification

Verify automatic rollback on apply failure and verification mismatch without endangering your desktop:

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/pytest \
  tests/test_transaction_safety.py \
  tests/test_color_scheme_applier.py \
  tests/test_global_theme_applier.py \
  tests/test_theme_installer.py \
  tests/test_kde_plasma6_integration.py -v
```

**Expected:** All rollback tests pass, verifying:
- Non-zero subprocess exit triggers automatic SHA256-verified rollback.
- Silent exit-0 verification mismatch (`ColorScheme` or `LookAndFeelPackage` unchanged) triggers automatic rollback.
- Corrupted snapshots are refused prior to restore.
- Failed Global Theme reinstall restores the previous theme directory intact.

---

## Emergency Manual Recovery

If any live KDE experiment leaves unexpected visual state:
1. Open **Backups & Restore** in PlasmaForge and restore your `Pre-Validation Baseline` snapshot.
2. Or restore your original Look & Feel / Color Scheme directly via KDE CLI:

```bash
plasma-apply-lookandfeel -a <your-original-LookAndFeelPackage>
plasma-apply-colorscheme <your-original-ColorScheme>
```
