# LegendCTL — technical architecture

Current as of `v3.0.2` (2027-01-02).

## What LegendCTL is

A standalone, local configuration and diagnostics tool for the **ZD Ultimate Legend** controller, shipping two surfaces that share the same protocol knowledge:
- **Desktop Windows app (`main_zd.py`, `zd_app/`):** DearPyGui UI reading/writing onboard settings over USB HID feature reports (`MI_02`, `VID_413D&PID_2104`), with Restore Points, Safe Import, Stick Check, Live Input, Controller Guide, and local Diagnostics.
- **Web app (`docs/app/` → live at `/LegendCTL/app/`):** Zero-bundler ES-module WebHID PWA (`index.html`, `app.js`, `usb.js`, `saved.js`, `pad.js`, `scene.js`, `theme.js`, `sw.js`, Three.js 3D controller view) running in Chrome/Edge with offline install support.

LegendCTL is deliberately **not** a remapper, virtual device, overlay, background service, or macro tool.

## Constraint architecture (enforced in tests)

- **Hard boundaries:** HID-only writes (`MI_02` feature reports), no drivers, no virtual devices, no input injection, no game-process hooking, no background service, no automation by the app (nothing is pressed from the PC, and there's no macro editor), no network calls, local-only data (`%APPDATA%\ZDUltimateLegend\`, plain JSON/JSONL).
- **Automated gates:** `tests/test_claim_boundaries.py` (forbidden overclaim phrases across EN/zh-CN/ko and exports), `tests/test_field_registry_drift.py` (`ControllerSnapshot` parity), `tests/test_i18n.py` (`en.json`/`zh-CN.json`/`ko.json` key & placeholder parity), `tests/test_shipped_source_hygiene.py`, `tests/test_trust_self_check.py` + `tools/generate_trust_manifest.py` (import/injection/driver gates).
- **Honest write reporting:** Every write reports its synchronous `WriteFile` **write outcome** (not a device ACK). Apply, Restore and Safe Import read back and compare every readable field they attempted, reporting matched, mismatched, and could-not-verify separately. Step size and lighting zones also verify/retry inline. Write-only fields are reported as sent, not verified.

## Package map

- **`zd_app/services/`** (zero UI imports):
  - `settings_service.py` — raw HID transport (`1055aaXX` feature reports), `WRITE_QUIET_S = 0.2` s inter-write spacing with `_setting_send_lock`, single `WriteOutcome` enum, budgeted batch reads, multi-controller fail-closed abstain. Every message names one of the controller's four profiles: the selected one (`select_profile` sends nothing; selecting another ends the session, so nothing that began in one goes on in another). `use_profile` makes the controller use one and asks whether it does; `read_info` asks for the firmware version and the profile in use.
  - `settings_apply_coordinator.py` & `write_verification.py` — apply pipeline + post-apply read-back sweep.
  - `restore_point_service.py` — full-state capture/restore with provenance-honest reads, verification, retention pruning, atomic temp-then-replace storage.
  - `stick_check/`, `diagnostic_bundle/`, `path_scrub.py`, `trust_self_check.py`, `single_copy.py`, `device_service.py`, `xinput.py`, `xinput_poll_service.py`.
- **`zd_app/storage/`** — atomic JSON/JSONL stores (settings, profiles, restore points, snapshot codec); corrupt files degrade to disclosure cards or logged no-ops. Restore points say which of the controller's profiles they're about.
- **`zd_app/ui/`** — DearPyGui `AppShell` (`app_shell.py`) with the website's layout. `pages/` has the pages with the controller's settings: `frame.py` (menu, picture, Apply bar), `page.py`, `kit.py` (rows and controls), `settings.py` and `profiles.py`. They edit a `Draft` (`draft.py`), one for each of the controller's profiles, and send nothing. `AppShell.apply_changes` is the only way to send edits: a restore point, a question if that's incomplete or a macro or key would be lost, the writes, and a read-back. `screens/` has the other pages (`stick_check.py`, `live_input.py`, `restore_points.py`, `safe_import.py`, `preferences.py`, `controller_guide.py`, `diagnostics.py`, `about.py`). Pictures of the controller are drawn from the web app's 3D model. Three load-bearing DPG seams:
  - **Threaded HID-job seam (`_run_hid_job`):** long HID flows run on a worker executor, completions drain at top of `_tick` on the render thread, and concurrent device-touching actions refuse while busy.
  - **Manual callbacks (`_run_clicks`):** callbacks execute between frames on the window thread so they see current screen state.
  - **Deferred modal swap (`_defer_modal_swap`):** DearPyGui hides same-pass modal swaps forever, so modal transitions tear down → render one frame → create.
- **`zd_app/i18n/`** — `en.json`, `zh-CN.json`, `ko.json`.
- **`docs/app/`** — WebHID PWA (`app.js`, `usb.js`, `saved.js`, `pad.js`, `scene.js`, `theme.js`, `sw.js`, `vendor/three.module.min.js`), served by GitHub Pages as it is in `main`.

## Data, testing & distribution

- **Data:** `%APPDATA%\ZDUltimateLegend\` for installed builds; local gitignored `zd_data/` for source runs.
- **Testing:** a `unittest` suite. Services test headlessly. Screens test against a mocked DearPyGui, and isolated tests draw the real window in a fresh process. 64-bit Python matching `.python-version` (currently `3.14.11`) with `dearpygui` installed; CI and release builds run the full suite on that same pinned runtime before building. Tier-2 font cells run only with `ZD_RENDER_MATRIX=full`.
- **Distribution:** `tools\build_release.ps1` → PyInstaller portable folder + ZIP + (when Inno Setup 6 is present) an installer, plus `SHA256SUMS.txt`. Official release files are built by `release-build.yml` from the release tag and carry build-provenance attestations (`gh attestation verify`). There is no Authenticode signature yet. No auto-update, no telemetry.
