<p align="center">
  <img src="docs/assets/legendctl-banner.png" alt="LegendCTL — unofficial, open-source Windows configurator for ZD Ultimate Legend controllers" width="100%">
</p>

# LegendCTL

*Unofficial Windows configurator for ZD Ultimate Legend controllers.*

[![Latest release](https://img.shields.io/github/v/release/EvilHumphrey/LegendCTL)](https://github.com/EvilHumphrey/LegendCTL/releases/latest)
[![License: MIT](https://img.shields.io/github/license/EvilHumphrey/LegendCTL)](LICENSE)
[![CI](https://img.shields.io/github/actions/workflow/status/EvilHumphrey/LegendCTL/ci.yml?branch=main&label=CI)](https://github.com/EvilHumphrey/LegendCTL/actions/workflows/ci.yml)
![Windows 10/11](https://img.shields.io/badge/Windows-10%2F11-0078D6)

LegendCTL is a free, open-source Windows app for reading and applying ZD Ultimate
Legend controller settings. It runs **standalone** — it talks directly to the
controller over USB-HID, so the official ZD app is **not required** to use it. It is
lightweight, fully local, and preserves your configuration across sessions. It
configures the controller's supported settings — it is not a firmware updater.
(Firmware updates use ZD's **separate** official firmware tool — not the config
app, and not LegendCTL.)

> **Independent third-party project. Not developed by, affiliated with, or
> endorsed by ZD Gaming.** "ZD Gaming" and "ZD Ultimate Legend" are used only
> to identify the controller this tool is compatible with; all trademarks are
> the property of their respective owners.

[**⬇ Download the latest release**](https://github.com/EvilHumphrey/LegendCTL/releases/latest) — Windows 10/11, portable ZIP or installer. First launch will likely show a SmartScreen prompt — [here's why, and how to verify your download](docs/install-windows-and-smartscreen.md).

## A look at it

<p align="center">
  <img src="docs/media/v300-sticks-dark.png" alt="LegendCTL Sticks page in the dark look: a picture of the controller, the sensitivity curve, deadzones and step size, with one Apply button at the bottom" width="100%">
</p>

<p align="center">
  <img src="docs/media/v300-profiles-light.png" alt="LegendCTL Profiles page in the light look: the four profiles on the controller, and the ones saved on the PC" width="49%">
  <img src="docs/media/v300-stick-check.png" alt="LegendCTL Stick Check results: stick jitter, where each stick stops, the circle and the triggers" width="49%">
</p>

<sub>The pictures show example data.</sub>

**Stick Check** measures your sticks and triggers in five short steps, about a minute in all: how much each stick
jitters at rest, where it stops when you let go, the circle it makes, and how far the triggers travel. Results are kept
per stick module, so you can compare before and after a swap. It only reads, and works with any XInput controller.

## Web version

**[Open LegendCTL in Chrome or Edge](https://evilhumphrey.github.io/LegendCTL/app/)** — nothing to install. It looks the same as
the Windows app and changes the same settings. Its profiles and restore points stay in your browser, and profile files work in both.

- **Before you start:** plug in only one controller by USB, on firmware 1.18 or newer, and close the ZD app and the LegendCTL Windows app.
  Chrome shows the page only the controllers you've allowed, so it may not notice a second one.
- **Settings only change when you press Apply.** Switching profiles happens right away. Apply then reads each setting back. A restore point is saved first.
- **Nothing you typed gets lost:** if the controller is unplugged, changes you hadn't applied are set aside, and you can bring them back.
- **Network:** your browser loads the page's own files from GitHub Pages, and checks for newer ones when you open it. The page sends
  your settings nowhere, and its content policy blocks other connections. Everything below about zero network calls is about the Windows app.
- **It has been tried on one real controller**, on firmware 1.24. The 3-point curves of older firmware haven't been.
- Stick Check and Live Input are only in the Windows app.
- The code is in [`docs/app`](docs/app), as readable files with no build step.

## Why LegendCTL?

Whether or not you use the official ZD app, here's what this one gives you. The
short version is **trust you can verify**:

- **Open source, MIT-licensed.** Every line is on GitHub — read it, build it
  yourself, fork it. Nothing is hidden.
- **Fully local — no network, no telemetry.** The LegendCTL process makes
  **zero** network calls — no telemetry, no analytics, no auto-update. (The
  About and Compatibility Report GitHub buttons hand a URL to your browser; the
  app itself opens no socket.) You don't have to take any of that
  on faith: you can
  [confirm the no-network behavior yourself](docs/verifying-no-network.md) in a
  couple of minutes.
- **No drivers, no virtual devices, no background service.** Nothing installs a
  driver or sits running in the background. Close the app and no process or
  service of it is left running.
- **Honest write reporting.** Every controller write reports its real outcome.
  Apply, Restore and Safe Import then read back every readable value they wrote
  and compare it, and say which ones are different or couldn't be read.
- **No macro editor, turbo, or automation.** It configures your controller; it never
  plays for you. That's a deliberate constraint enforced by tests, not a missing
  feature. A macro you made in the ZD app is shown, and kept when you save or
  restore a profile with it.
- **A safety net by default, with optional file logging.** Device-touching
  changes capture a **Restore Point** first, and LegendCTL asks before it goes on
  without a complete one. What the app did is written to a local record
  (`wear_ledger/`, keeps up to 10 older files), and there are two [Recovery](#recovery--if-your-controller-feels-off) paths back.
  Rotating operational logs (`logs/zd_wrapper.log`, home-path and
  device-instance scrubbed) are configurable in **Settings → Logging
  Verbosity** (`Off` / `Quiet` / `Normal` / `Verbose`), so you can disable
  operational file logging whenever you prefer.

That's the whole pitch: a small, auditable, no-surprises tool for your controller
— open where closed software is opaque, local by design, and honest about what it
can and can't do.

## Install

**Two ways to get it, both shipping the exact same wrapper executable** — the
portable ZIP is the simplest and needs no admin rights; the installer adds
Start-Menu/uninstaller integration. In the file names below, `<version>` is the
release number shown on the [latest release](https://github.com/EvilHumphrey/LegendCTL/releases/latest) page.

- **Portable ZIP (recommended).** Download `ZDUltimateLegend-v<version>-windows.zip`
  from the [latest release](https://github.com/EvilHumphrey/LegendCTL/releases/latest),
  extract anywhere, and run `ZD Ultimate Legend.exe`. No admin, no UAC prompt, no
  installer; uninstall by deleting the folder. Settings persist in
  `%APPDATA%\ZDUltimateLegend\` regardless of where the folder lives — so it runs
  from anywhere, including a thumb drive.
- **Installer.** Download `ZDUltimateLegend-v<version>-Setup.exe` from the same
  release. It installs to `%ProgramFiles%\ZDUltimateLegend\` (requires admin — a
  UAC prompt; installing under Program Files means only administrators can modify
  the app files), adds a Start Menu entry under "ZD Ultimate Legend Wrapper",
  registers an uninstaller in Windows Settings → Apps, and optionally adds a
  desktop shortcut (unchecked by default). The only difference from the ZIP is the
  install/uninstall machinery; the wrapper itself is identical.
- **winget (available) / Scoop (planned).** Install from the
  [Windows Package Manager community repository](https://github.com/microsoft/winget-pkgs/tree/master/manifests/e/EvilHumphrey/LegendCTL)
  with `winget install --id EvilHumphrey.LegendCTL --exact`. The community
  catalog can trail the newest GitHub release while an update is
  validated; `winget show --id EvilHumphrey.LegendCTL --exact` reports the
  version it currently carries. A Scoop bucket is still planned.

> **A note on names.** The project is named **LegendCTL**, but the application
> window, Start Menu entry, and executable still carry the legacy name *ZD
> Ultimate Legend Wrapper* / `ZD Ultimate Legend.exe` — it is the same program,
> and the download files keep those legacy names too.

### First-run SmartScreen, and verifying your download

Because the build is currently **unsigned** (no Authenticode certificate — see the
[code-signing policy](docs/code-signing-policy.md) for the SignPath Foundation plan),
a couple of things are expected and normal on first launch:

- **SmartScreen warning.** The first time you run it, Windows SmartScreen will
  likely show a "Windows protected your PC" / "unrecognized app" prompt.
  SmartScreen weighs code signing and download reputation, so the exact behavior
  can vary (and enterprise policy can change it) — the prompt is not in itself a
  sign of malware. A matching hash alone is not a reason to bypass the warning.
  Choose **More info → Run anyway** only if you independently trust the source
  and accept the risk of running an unsigned build.
- **Verify the published SHA-256.** Every release publishes `SHA256SUMS.txt`,
  which lists the hash of each downloadable artifact (the `-windows.zip` and the
  `-Setup.exe`). A match detects a mismatch or corruption relative to that
  checksum. Because the artifact and checksum come from the same release
  channel, the hash alone does **not** authenticate the publisher:

  ```powershell
  Get-FileHash ".\ZDUltimateLegend-v<version>-windows.zip" -Algorithm SHA256
  ```

  Compare the output against the matching value in `SHA256SUMS.txt`. For an
  authenticated build-origin check on v2.5.0+ releases, also follow the GitHub
  attestation steps in the install guide.
- **Antivirus false positives.** PyInstaller-packaged apps (this is one) are a
  well-known source of heuristic AV false-positives, because the self-extracting
  bundle pattern resembles some packers. If your AV flags the build, you can
  cross-check it on [virustotal.com](https://www.virustotal.com/) against many engines.

The full walkthrough, with screenshots, is in the
[Windows install guide](docs/install-windows-and-smartscreen.md).

## Disclaimer & risk

ZD Gaming asked that this project carry the following disclaimer, which it
reproduces verbatim:

> This software is not developed or endorsed by ZD Gaming. Use at your own risk, and any controller issue caused by using this tool is not covered under the official warranty.

Beyond that: LegendCTL is provided **"as is", without warranty of any kind**,
express or implied, to the maximum extent permitted by applicable law. You
assume all risk arising from its use. It writes settings to controller hardware
over USB/HID and reports each field's write outcome; Apply, Restore and Safe
Import additionally read back and compare every readable field they wrote. There
is always a **Recovery** path
(see below), but you are responsible for how you use it.

See [SECURITY.md](.github/SECURITY.md) for the security posture,
[docs/verifying-no-network.md](docs/verifying-no-network.md) to confirm the
"no network" claim yourself, [NOTICE](NOTICE) for affiliation and third-party
license details, and the [code-signing policy](docs/code-signing-policy.md) for
how releases are (will be) signed.

## Quick start

1. Plug a ZD Ultimate Legend controller into a USB port.
2. Launch `ZD Ultimate Legend.exe` (Start Menu shortcut after an installer install,
   or by extracting the ZIP and double-clicking). On first launch you may see the
   [SmartScreen prompt](#first-run-smartscreen-and-verifying-your-download). A
   checksum match detects a changed download but does not authenticate its
   publisher; use the attestation guide where available, and choose **More info →
   Run anyway** only if you independently trust the source and accept the
   unsigned-build risk.
3. The app auto-reads current controller state on connect.
4. Pick a page on the left, change what you like, and press **Apply** at the bottom.
   Nothing is sent before that. The Profiles page shows all four profiles on the
   controller and the ones saved on your PC.

## Features

Controller settings. They're sent together when you press Apply, which saves a
Restore Point first, reports each setting's write outcome, and then reads every
readable one back to compare it:

- **All four profiles on the controller:** look at one, change it, or switch to it.
  They're the same four the ZD app shows
- Sticks: deadzones, sensitivity curves (3-point, plus 8-point on firmware v1.24+),
  flipped directions, step size
- Triggers: range, travel and trigger rumble
- All 16 buttons
- Extra buttons (M1–M4, LM, RM, LK, RK): each presses a controller button for as
  long as you hold it. Macros and keyboard keys from the ZD app are shown and kept,
  not made or edited here
- Rumble, and the three lights
- USB polling rate (250–8000 Hz; 8000 needs firmware v1.18+)
- Saved profiles: save, load and delete them on your PC, or import a file. Import
  shows what's in it before anything is sent

Checking and safety:

- **Restore Points:** saved before every change, and restored setting by setting with
  a read-back
- **Stick Check:** jitter, where the sticks stop, their circle and trigger travel in
  about a minute, kept per stick module to compare
- **Live Input:** sticks, triggers and buttons as Windows gets them, to try a change.
  An extra button shows up as the button it presses
- **Controller Guide:** the shortcuts that work on the controller itself
- **Diagnostics:** a self-check of the app's own code, a compatibility report, and a
  Diagnostic Bundle with local paths removed, which you choose to make
- Dark and light look, and English, Simplified Chinese and Korean

Deliberately absent (constraint architecture, enforced by tests): no drivers, no
virtual devices, no input injection, no macro editor/turbo/automation, no background
service, no network calls, no telemetry, no auto-update. See
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). You can confirm the no-network
behavior yourself in a couple of minutes — see
[docs/verifying-no-network.md](docs/verifying-no-network.md).

## Will it work on my controller?

**If you have a ZD Ultimate Legend, the core settings very likely work.** The app
was developed and bench-tested on a **single ZD Ultimate Legend unit**, on the
firmware it ran — **known-working firmware: v1.18 (including 8K polling) and v1.24
(including the 8-point sensitivity curves), verified through the latest v1.24 "0609"
optimized-latency build.**

The ZD Ultimate Legend ships in **six controller variants** with different stick
modules and firmware revisions. Other firmware versions, the other variants, and
different stick modules are **best-effort**: the HID protocol this app relies on
may differ, so some settings may read or write differently — or not at all — on
hardware that wasn't on the bench. The important part is that the app is built to
**report unsupported paths and write-only fields explicitly rather than pretend a
write succeeded** — and there is always the [Recovery](#recovery--if-your-controller-feels-off)
path if something looks off. If a setting misbehaves on your unit, please
[report it](.github/SUPPORT.md) with the requested signature data and logs.

See the maintained [compatibility matrix](docs/compatibility-matrix.md) for the
current evidence ledger and the status taxonomy used for community reports.

## Recovery — if your controller feels off

If the controller starts behaving oddly after changing settings (whether with
this tool or any other), there is always a clear way back:

1. **Official ZD app → "Restore to default".** Open the official ZD Gaming app,
   use its *Restore to default* function, then re-apply your preferred settings.
   This is the vendor's own known-good reset and the most reliable recovery path.
2. **Wrapper Restore Points.** Before risky operations this app attempts to
   capture a Restore Point — a snapshot of the app-readable settings. Open **Restore
   Points** in the sidebar and restore an earlier one to roll back the settings
   this app can write. Restore Points cover app-supported, app-readable settings
   (they are not a full firmware/factory backup); each point states exactly what
   it captured.

Between the vendor's "Restore to default" and the wrapper's Restore Points, you
have two recovery paths back.

## Getting help

Start with the **[FAQ](docs/FAQ.md)** — it answers the common questions (is it
safe? do I need the official app? why the SmartScreen warning? does it phone
home? will it work on my controller?).

Bug reports and questions are welcome through GitHub. Please read
[SUPPORT.md](.github/SUPPORT.md) first — it explains what belongs in an **Issue** (a
reproducible bug, filed with the data the bug-report form asks for) versus a
**Discussion** (questions and general help), and what this best-effort hobby
project can and cannot support. There is no private DM or email support
channel; reports for untested hardware need the requested signature data and
logs attached or they will be closed.

## Build from source

Requires **64-bit Python matching `.python-version`** (currently `3.14.11`;
both CI tests and official release builds use the exact pin in
`.python-version` — see
[docs/code-signing-policy.md](docs/code-signing-policy.md)). The pinned
`dearpygui==2.3.1` ships prebuilt wheels only for specific
Python versions and architectures, so other interpreters may need to compile it
from source.

```powershell
python -m venv .venv-zd
.venv-zd\Scripts\pip install -r requirements.txt
.venv-zd\Scripts\pythonw main_zd.py
```

`pythonw` (no console window) is preferred over `python` for normal use. If the
window doesn't appear, re-run with `python` to see startup errors in the console.

**Build a release:**

```powershell
.\tools\setup_dev_env.ps1
.\tools\build_release.ps1
.\tools\smoke_release.ps1 -DurationSeconds 5
```

The release setup downloads the reviewed Python closure once, verifies every
wheel against `requirements-release.lock`, then installs the build environment
offline. `build_release.ps1` refuses an unproven venv and does not resolve or
install packages itself. See [the release dependency lock](docs/release-dependency-lock.md)
for the refresh procedure and the separate Inno Setup/Chocolatey residual.

Build from a clean committed checkout. The builder exports the selected commit
into an isolated source directory and records source and artifact hashes in
`SOURCE_PROVENANCE.json`. The output directory must not already exist; use
`-ArtifactDestination <new-directory>` to preserve an earlier build. Building
does not install the app or update shortcuts. See [local build provenance](docs/BUILD_PROVENANCE.md)
for accepted generated files, retained diagnostics and verification limits.

Output: `dist/ZDUltimateLegend-v<version>/ZD Ultimate Legend.exe` plus a
distributable ZIP. If [Inno Setup 6](https://jrsoftware.org/isdl.php) is installed
(`C:\Program Files (x86)\Inno Setup 6\ISCC.exe`), an installer `.exe` is produced
too; the build falls back to ZIP-only when Inno isn't present.

**Run the test suite:**

```powershell
.venv-zd\Scripts\python -m unittest discover tests -p "test_*.py"
```

## Architecture

Full technical architecture: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Short map:

- `zd_app/services/` — business logic, zero UI imports: settings transport + apply
  coordinator (per-field write outcomes, and verify/retry for step size and
  lighting zones), restore points, stick check, diagnostic bundle, and a
  check that only one copy runs.
- `zd_app/storage/` — JSON/JSONL stores with atomic writes: wrapper profiles, app
  settings, restore points, snapshot codec.
- `zd_app/ui/` — Dear PyGui pages + the AppShell coordinator, including Apply and its
  read-back, the threaded HID-job seam (long device
  flows run off the render thread), and the modal-swap seam (encodes DearPyGui's
  modal-rendering law).
- `zd_app/i18n/` — locale loader + `en.json` / `zh-CN.json` / `ko.json` (full parity gate).
- The shipped application imports nothing outside `zd_app/`, `main_zd.py`, and the
  build tools — a boundary enforced by tests.

## License

Project license: MIT (c) 2026 EvilHumphrey; see the repository `LICENSE` file
for the full text. Bundled third-party components retain their original
licenses; see **About → Licenses** in the running app for full text. License
files also live under `assets/licenses/`.

## Acknowledgments

LegendCTL was built with substantial AI assistance, under human direction and
review throughout. Much of the reverse-engineering, implementation, test-writing,
and adversarial code review was done by AI agents — with all changes
human-reviewed, hardware-facing changes tested on the documented real controller
where applicable, and every release shipped by the maintainer.

- **Claude** (Anthropic) — primary development, reverse-engineering research, and
  code review, via Claude Code.
- **Codex / GPT-5.6** (OpenAI) — implementation lanes, independent
  second-perspective review, and adversarial release gates.
- **GPT-5.6 / GPT-5.5 (via Hermes)** — cross-model review, localization, and strategy.

This project's posture is honesty by design, so it says that plainly.

## Historical: lineage

LegendCTL began as a controller-input latency-analysis tool; that earlier
code is a separate project and is not part of this repository. The wrapper is a
ground-up tool for the ZD Ultimate Legend specifically.
